"""Schedules of jobs: Home Assistant automations made from a blueprint.

The integration installs one blueprint (blueprints/run_job.yaml) and makes one
automation per scheduled job in automations.yaml, as the automation editor does.
The user changes the schedule there; the integration makes it once and never
writes it again. The automation's traces are the job's run history.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util.file import write_utf8_file_atomic
from homeassistant.util.yaml import dump, load_yaml

from ._definition import DAYS, JobDefinition
from ._models import DockerData
from .apps import SCHEDULE_MADE, SCHEDULE_OFF, SCHEDULE_WANTED, AppManager
from .const import _LOGGER, DOMAIN

BLUEPRINT = Path(__file__).parent / "blueprints" / "run_job.yaml"
BLUEPRINT_PATH = f"{DOMAIN}/run_job.yaml"  # under blueprints/automation
AUTOMATIONS_FILE = "automations.yaml"
# a job with no schedule of its own that the user schedules: daily at 03:00
DEFAULT_AT = "03:00"


def automation_id(app_key: str, service: str) -> str:
    return re.sub(r"[^a-z0-9_]", "_", f"{DOMAIN}_{app_key}_{service}".lower())


def schedule_input(job: JobDefinition) -> tuple[list[dict], list[dict]]:
    """The triggers and conditions of a job's schedule."""
    schedule = job.schedule
    if schedule is not None and schedule.every:
        minutes = schedule.every // 60
        if minutes < 60:
            return [{"trigger": "time_pattern", "minutes": f"/{minutes}"}], []

        if minutes == 24 * 60:  # a time pattern has no hour 24
            return [{"trigger": "time", "at": "00:00:00"}], []

        return [
            {"trigger": "time_pattern", "hours": f"/{minutes // 60}", "minutes": 0}
        ], []

    at = schedule.at if schedule and schedule.at else DEFAULT_AT
    triggers = [{"trigger": "time", "at": f"{at}:00"}]
    days = schedule.days if schedule else []
    if days and set(days) != set(DAYS):
        return triggers, [{"condition": "time", "weekday": list(days)}]

    return triggers, []


def automation_config(
    app_key: str, name: str, service: str, job: JobDefinition
) -> dict:
    triggers, conditions = schedule_input(job)
    return {
        "id": automation_id(app_key, service),
        "alias": f"{name}: {service}",
        "description": (
            f"Runs the {service} job of {name} on its schedule. Made by Docker "
            "Apps: change the schedule here; Docker Apps doesn't change it again."
        ),
        "use_blueprint": {
            "path": BLUEPRINT_PATH,
            "input": {
                "app": app_key,
                "service": service,
                "schedule": triggers,
                "conditions": conditions,
                "timeout": 0,
            },
        },
    }


def _read_automations(path: str) -> list | None:
    """automations.yaml as a list; None when there is none (another setup)."""
    if not os.path.isfile(path):
        return None

    data = load_yaml(path)
    if data is None:
        return []

    if not isinstance(data, list):
        raise HomeAssistantError(f"{path} is not a list of automations")

    return data


def add_automations(path: str, configs: list[dict]) -> list[str] | None:
    """Add the automations whose id is not there yet; their ids, or None when
    there is no automations.yaml."""
    current = _read_automations(path)
    if current is None:
        return None

    ids = {a.get("id") for a in current if isinstance(a, dict)}
    new = [c for c in configs if c["id"] not in ids]
    if new:
        write_utf8_file_atomic(path, dump([*current, *new]))

    return [c["id"] for c in new]


def remove_automations(path: str, ids: set[str]) -> bool:
    current = _read_automations(path)
    if not current:
        return False

    kept = [a for a in current if not (isinstance(a, dict) and a.get("id") in ids)]
    if len(kept) == len(current):
        return False

    write_utf8_file_atomic(path, dump(kept))
    return True


def install_blueprint(target: str) -> bool:
    """Put the blueprint where Home Assistant reads blueprints; True when it
    changed. It is the integration's: a changed copy is replaced."""
    text = BLUEPRINT.read_text(encoding="utf-8")
    try:
        with open(target, encoding="utf-8") as file:
            if file.read() == text:
                return False
    except OSError:
        pass

    os.makedirs(os.path.dirname(target), exist_ok=True)
    write_utf8_file_atomic(target, text)
    return True


class Schedules:
    """Makes and removes the automations of jobs."""

    def __init__(self, hass: HomeAssistant, manager: AppManager):
        self.hass = hass
        self.manager = manager
        self._lock = asyncio.Lock()
        self._warned = False

    @property
    def automations_path(self) -> str:
        return self.hass.config.path(AUTOMATIONS_FILE)

    async def async_setup(self) -> None:
        target = self.hass.config.path("blueprints", "automation", BLUEPRINT_PATH)
        try:
            await self.hass.async_add_executor_job(install_blueprint, target)
        except OSError as err:
            _LOGGER.warning("Can't install the job blueprint at %s: %s", target, err)

    def entity_id(self, app_key: str, service: str) -> str | None:
        """The automation of a job, while it exists."""
        return er.async_get(self.hass).async_get_entity_id(
            "automation", "automation", automation_id(app_key, service)
        )

    async def async_sync(self, data: DockerData) -> None:
        """Make the schedules that are wanted: those the user asked for, and the
        jobs of hand-written apps that have a schedule and none yet."""
        manager = self.manager
        configs: list[tuple[str, str, dict]] = []
        for app_key, definition in list(manager.definitions.items()):
            app = data.apps.get(app_key)
            # an app being installed is not known as a store app yet: the install
            # records what the user chose for its jobs
            if app is None or app_key in manager.installing:
                continue

            settings = manager.get(app_key)
            for service, job in definition.jobs.items():
                state = settings.schedules.get(service)
                if state is None:
                    # a store app's jobs wait for the user (an app installed
                    # before jobs existed has no record)
                    state = (
                        SCHEDULE_WANTED
                        if job.schedule and not settings.store
                        else SCHEDULE_OFF
                    )
                    await manager.async_set_schedule(app_key, service, state)

                if state == SCHEDULE_WANTED:
                    name = manager.display_name(app)
                    configs.append(
                        (
                            app_key,
                            service,
                            automation_config(app_key, name, service, job),
                        )
                    )

        if configs:
            await self._async_add(configs)

    async def async_create(self, app_key: str, service: str, data: DockerData) -> None:
        """The user wants a job on a schedule (again)."""
        definition = self.manager.definitions.get(app_key)
        if definition is None or service not in definition.jobs:
            raise HomeAssistantError(f"{app_key} has no job {service}")

        await self.manager.async_set_schedule(app_key, service, SCHEDULE_WANTED)
        app = data.apps[app_key]
        config = automation_config(
            app_key, self.manager.display_name(app), service, definition.jobs[service]
        )
        if not await self._async_add([(app_key, service, config)]):
            raise HomeAssistantError(
                f"No schedule made: Home Assistant has no {AUTOMATIONS_FILE}"
            )

    async def async_remove(self, app_key: str, services: list[str]) -> None:
        """The automations of an app's jobs, when the app is uninstalled."""
        ids = {automation_id(app_key, s) for s in services}
        if not ids:
            return

        async with self._lock:
            changed = await self.hass.async_add_executor_job(
                remove_automations, self.automations_path, ids
            )

        if changed:
            await self._async_reload()

        # as the automation editor does: an entry left behind would show a
        # schedule when the app is installed again
        registry = er.async_get(self.hass)
        for service in services:
            if entity_id := self.entity_id(app_key, service):
                registry.async_remove(entity_id)

    async def _async_add(self, configs: list[tuple[str, str, dict]]) -> bool:
        async with self._lock:
            added = await self.hass.async_add_executor_job(
                add_automations, self.automations_path, [c for _, _, c in configs]
            )

        if added is None:
            if not self._warned:
                self._warned = True
                _LOGGER.warning(
                    "Jobs are not scheduled: Home Assistant has no %s (automations "
                    "set up another way). Run them with docker_apps.run_job",
                    AUTOMATIONS_FILE,
                )

            return False

        for app_key, service, _ in configs:
            await self.manager.async_set_schedule(app_key, service, SCHEDULE_MADE)

        if added:
            await self._async_reload()

        return True

    async def _async_reload(self) -> None:
        if self.hass.services.has_service("automation", "reload"):
            await self.hass.services.async_call("automation", "reload", blocking=True)
