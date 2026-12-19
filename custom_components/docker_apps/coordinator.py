"""Coordinators: Docker state (events + reconcile), stats, disk usage and updates."""

# cspell:words debouncer

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from ._docker_client import DockerClient, DockerError, container_key, inspect_details
from ._models import LABEL_HELPER, LABEL_SERVICE, ContainerStats, DiskUsage, DockerData
from .apps import AppManager, AppUpdate
from .catalog import Catalog
from .const import _LOGGER, DOMAIN, EVENT_DOCKER

if TYPE_CHECKING:
    from .app_entities import AppEntities
    from .schedules import Schedules

RECONCILE_INTERVAL = timedelta(seconds=60)
# between refreshes for Docker events; Home Assistant's own 10 s would show a
# container as running long after it stopped
EVENT_REFRESH_COOLDOWN = 1
STATS_INTERVAL = timedelta(seconds=30)
DISK_INTERVAL = timedelta(hours=1)
FORWARDED_EVENTS = {
    "start",
    "die",
    "oom",
    "restart",
    "health_status: healthy",
    "health_status: unhealthy",
}
# how a container ends when stopped on purpose (Ctrl+C, docker stop, kill)
NORMAL_EXIT_CODES = (0, 130, 137, 143)
LOG_READS = 4  # log reads at a time, after a start with many stopped containers
# a log line that says why a container stopped
ERROR_LINE = re.compile(
    r"\b(error|fatal|panic|exception|failed|denied)\b", re.IGNORECASE
)


@dataclass
class DockerAppsRuntime:
    client: DockerClient
    manager: AppManager
    catalog: Catalog
    docker: DockerCoordinator
    stats: StatsCoordinator
    disk: DiskCoordinator
    updates: UpdatesCoordinator
    read_only: bool
    # options at setup, so the update listener can tell options from repositories
    options: dict
    # called with the key of an app whose device was removed
    app_removed: list[Callable[[str], None]] = field(default_factory=list)
    # entities the apps declare (x-docker-apps)
    app_entities: AppEntities | None = None
    # the automations that run jobs on their schedule
    schedules: Schedules | None = None
    # clean-ups running or waiting: Docker blocks image and volume lists meanwhile
    pruning: int = 0
    # the last images, volumes and networks shown, for while a clean-up runs
    resources: dict | None = None


type DockerAppsConfigEntry = ConfigEntry[DockerAppsRuntime]


class DockerCoordinator(DataUpdateCoordinator[DockerData]):
    """Containers grouped into apps; refreshed by Docker events and every minute."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: DockerClient):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_docker",
            update_interval=RECONCILE_INTERVAL,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=EVENT_REFRESH_COOLDOWN, immediate=True
            ),
        )
        self.client = client
        # container id -> inspect details; dropped when an event touches the container
        self._details: dict[str, dict] = {}

    async def _async_update_data(self) -> DockerData:
        try:
            data = await self.client.async_fetch()
            # details read while the container changed, or whose event was missed,
            # no longer match the state in the list: read them again
            missing = [
                c
                for c in data.containers.values()
                if self._details.get(c.id, {}).get("state") != c.state
            ]
            inspects = await asyncio.gather(
                *(self.client.async_container_inspect(c.id) for c in missing),
                return_exceptions=True,
            )
        except DockerError as err:
            raise UpdateFailed(f"Docker is not reachable: {err}") from err

        for container, inspect in zip(missing, inspects, strict=True):
            if isinstance(inspect, dict):
                self._details[container.id] = {
                    **inspect_details(inspect),
                    "state": container.state,
                }
            else:
                self._details.pop(container.id, None)

        await self._async_last_logs(
            [
                c
                for c in missing
                if self._details.get(c.id, {}).get("exit_code")
                not in (None, *NORMAL_EXIT_CODES)
            ]
        )
        ids = {c.id for c in data.containers.values()}
        self._details = {k: v for k, v in self._details.items() if k in ids}
        for container in data.containers.values():
            for name, value in self._details.get(container.id, {}).items():
                if name != "state":
                    setattr(container, name, value)

        return data

    async def _async_last_logs(self, failed: list) -> None:
        """Why containers that ended with an error stopped, shown on the app
        card: the last log line that reads like an error, else the last line.
        Read once per stop (the details are dropped when the container changes)."""

        limit = asyncio.Semaphore(LOG_READS)

        async def last(container) -> str | None:
            # a Docker event can drop the details meanwhile (a restart loop)
            tty = self._details.get(container.id, {}).get("tty", False)
            try:
                async with limit:
                    text = await self.client.async_container_logs(
                        container.id, tail=20, tty=tty
                    )
            except (DockerError, aiohttp.ClientError, TimeoutError) as err:
                # the reason is a help, not worth failing the refresh for
                _LOGGER.debug("No log of %s: %s", container.name, err)
                return None

            lines = [line.strip() for line in text.splitlines() if line.strip()]
            errors = [line for line in lines if ERROR_LINE.search(line)]
            line = (errors or lines or [None])[-1]
            return line[:300] if line else None

        lines = await asyncio.gather(*(last(c) for c in failed))
        for container, line in zip(failed, lines, strict=True):
            if (details := self._details.get(container.id)) is not None:
                details["last_log"] = line

    async def async_watch_events(self) -> None:
        """Listen to Docker events forever, reconnecting with a back-off."""
        delay = 5
        while True:
            # events were missed while the stream was down: read details again
            self._details.clear()
            try:
                async for event in self.client.async_events({"type": ["container"]}):
                    delay = 5
                    self._handle_event(event)
            except asyncio.CancelledError:
                raise
            except (DockerError, OSError, ValueError) as err:
                _LOGGER.debug("Docker event stream closed: %s", err)

            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)

    def _handle_event(self, event: dict) -> None:
        action = event.get("Action") or event.get("status") or ""
        attributes = (event.get("Actor") or {}).get("Attributes") or {}
        # health checks run `exec` every interval; they change nothing to show
        if attributes.get(LABEL_HELPER) or action.startswith(
            ("exec_", "top", "attach", "resize")
        ):
            return

        self._details.pop((event.get("Actor") or {}).get("ID", ""), None)
        if action in FORWARDED_EVENTS:
            name = attributes.get("name", "")
            key, app = container_key(attributes, name)
            self.hass.bus.async_fire(
                EVENT_DOCKER,
                {
                    "app": app,
                    "container": key,
                    "name": name,
                    "service": attributes.get(LABEL_SERVICE),
                    "action": action.replace("health_status: ", ""),
                    "type": "health" if action.startswith("health_status") else "state",
                    "exit_code": attributes.get("exitCode"),
                },
            )

        self.hass.async_create_task(self.async_request_refresh())


class StatsCoordinator(DataUpdateCoordinator[dict[str, ContainerStats]]):
    def __init__(self, hass, entry, client: DockerClient, docker: DockerCoordinator):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_stats",
            update_interval=STATS_INTERVAL,
        )
        self.client = client
        self.docker = docker
        self._semaphore = asyncio.Semaphore(8)

    async def _async_update_data(self) -> dict[str, ContainerStats]:
        running = [c for c in self.docker.data.containers.values() if c.running]

        async def one(container):
            async with self._semaphore:
                try:
                    return container.key, await self.client.async_container_stats(
                        container.id
                    )
                except DockerError:
                    return container.key, None

        results = await asyncio.gather(*(one(c) for c in running))
        return {key: stats for key, stats in results if stats is not None}


class DiskCoordinator(DataUpdateCoordinator[DiskUsage]):
    def __init__(self, hass, entry, client: DockerClient):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_disk",
            update_interval=DISK_INTERVAL,
        )
        self.client = client

    async def _async_update_data(self) -> DiskUsage:
        try:
            return await self.client.async_disk_usage()
        except DockerError as err:
            raise UpdateFailed(str(err)) from err


class UpdatesCoordinator(DataUpdateCoordinator[dict[str, AppUpdate]]):
    """Refresh repositories and check managed apps for updates."""

    def __init__(
        self,
        hass,
        entry,
        manager: AppManager,
        catalog: Catalog,
        docker: DockerCoordinator,
        hours: int,
    ):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_updates",
            update_interval=timedelta(hours=hours),
        )
        self.manager = manager
        self.catalog = catalog
        self.docker = docker
        self._on_hold: set[str] = set()

    async def _async_update_data(self) -> dict[str, AppUpdate]:
        return await self._async_check(refresh_catalog=True)

    async def async_check_now(self, refresh_catalog: bool = False) -> None:
        if refresh_catalog:
            self.manager.registry.clear_cache()

        self.async_set_updated_data(await self._async_check(refresh_catalog))

    async def _async_check(self, refresh_catalog: bool) -> dict[str, AppUpdate]:
        if refresh_catalog:
            await self.catalog.async_refresh()

        results = await self.manager.async_check_updates(
            self.docker.data, self.catalog.apps
        )
        self._sync_hold_issues(results)
        return results

    def _sync_hold_issues(self, results: dict[str, AppUpdate]) -> None:
        """One repair issue per app whose update waits for a manual database upgrade."""
        on_hold = {key for key, update in results.items() if update.blocked}
        for app_key in on_hold:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"update_on_hold_{app_key}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="update_on_hold",
                translation_placeholders={
                    "app": app_key,
                    "reason": results[app_key].blocked,
                },
            )

        # also for apps that are no longer managed or installed
        for app_key in self._on_hold - on_hold:
            ir.async_delete_issue(self.hass, DOMAIN, f"update_on_hold_{app_key}")

        self._on_hold = on_hold
