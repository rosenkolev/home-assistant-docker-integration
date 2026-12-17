"""Docker Apps: monitor, manage and update Docker compose apps from Home Assistant."""

# cspell:words hassio webcomponent

from __future__ import annotations

from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url, async_remove_panel
from homeassistant.components.http import StaticPathConfig
from homeassistant.components.panel_custom import async_register_panel
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.typing import ConfigType

from ._docker_client import DockerClient, DockerError
from ._registry import RegistryClient
from .app_entities import AppEntities
from .apps import AppManager
from .catalog import Catalog, Repository
from .const import (
    CONF_APPS_ROOT,
    CONF_DATA_ROOT,
    CONF_DOCKER_URL,
    CONF_FILE_OWNER,
    CONF_READ_ONLY,
    CONF_REPO_KIND,
    CONF_REPO_URL,
    CONF_UNTRACKED,
    CONF_UPDATE_HOURS,
    DEFAULT_APPS_ROOT,
    DEFAULT_DATA_ROOT,
    DEFAULT_DOCKER_URL,
    DEFAULT_FILE_OWNER,
    DEFAULT_UPDATE_HOURS,
    DOMAIN,
    FRONTEND_URL,
    PANEL_URL,
    SUBENTRY_REPOSITORY,
    parse_owner,
)
from .coordinator import (
    DiskCoordinator,
    DockerAppsConfigEntry,
    DockerAppsRuntime,
    DockerCoordinator,
    StatsCoordinator,
    UpdatesCoordinator,
)
from .entity import (
    app_identifier,
    async_forget_app,
    async_link_mqtt_devices,
    async_remove_stale_devices,
    async_update_app_devices,
    host_identifier,
)
from .schedules import Schedules
from .services import async_register_services
from .websocket import async_register_websocket

# seconds after the MQTT broker settings changed before the apps get them
MQTT_SYNC_DELAY = 10

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PANEL_VERSION = "98"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    await hass.http.async_register_static_paths(
        [StaticPathConfig(FRONTEND_URL, str(Path(__file__).parent / "www"), False)]
    )
    # dashboard card "Docker Apps": the app launcher
    add_extra_js_url(hass, f"{FRONTEND_URL}/docker-apps-cards.js?v={PANEL_VERSION}")
    async_register_websocket(hass)
    async_register_services(hass)
    return True


def _repositories(entry: DockerAppsConfigEntry) -> list[Repository]:
    return [
        Repository(
            url=s.data[CONF_REPO_URL],
            kind=s.data[CONF_REPO_KIND],
            name=s.data.get("name") or s.title,
        )
        for s in entry.subentries.values()
        if s.subentry_type == SUBENTRY_REPOSITORY
    ]


def _owner(value: str | None) -> tuple[int, int] | None:
    try:
        return parse_owner(value)
    except ValueError:
        # the options form checks it; an older or edited entry falls back
        return parse_owner(DEFAULT_FILE_OWNER)


async def async_setup_entry(hass: HomeAssistant, entry: DockerAppsConfigEntry) -> bool:
    config = {**entry.data, **entry.options}
    client = DockerClient(config.get(CONF_DOCKER_URL, DEFAULT_DOCKER_URL))
    # also runs when the setup fails half way
    entry.async_on_unload(client.async_close)
    try:
        await client.async_connect()
    except DockerError as err:
        raise ConfigEntryNotReady(f"Docker is not reachable: {err}") from err

    session = async_get_clientsession(hass)
    manager = AppManager(
        hass,
        entry.entry_id,
        client,
        RegistryClient(session),
        config.get(CONF_APPS_ROOT, DEFAULT_APPS_ROOT),
        config.get(CONF_DATA_ROOT, DEFAULT_DATA_ROOT),
        untracked=config.get(CONF_UNTRACKED),
        http=session,
        owner=_owner(config.get(CONF_FILE_OWNER, DEFAULT_FILE_OWNER)),
    )
    await manager.async_setup()
    # how an update of this container went
    manager.start_task = lambda job, name: entry.async_create_background_task(
        hass, job, name
    )
    if await manager.async_check_self_update_at_start():
        manager.start_task(manager.async_watch_self_update(), f"{DOMAIN} self-update")

    catalog = Catalog(hass, entry.entry_id, session)
    await catalog.async_load(_repositories(entry))

    docker = DockerCoordinator(hass, entry, client)
    runtime = DockerAppsRuntime(
        client=client,
        manager=manager,
        catalog=catalog,
        docker=docker,
        stats=StatsCoordinator(hass, entry, client, docker),
        disk=DiskCoordinator(hass, entry, client),
        updates=UpdatesCoordinator(
            hass,
            entry,
            manager,
            catalog,
            docker,
            config.get(CONF_UPDATE_HOURS, DEFAULT_UPDATE_HOURS),
        ),
        read_only=config.get(CONF_READ_ONLY, False),
        options=dict(entry.options),
    )
    runtime.app_entities = AppEntities(hass, entry)
    runtime.schedules = Schedules(hass, manager)
    entry.runtime_data = runtime

    await docker.async_config_entry_first_refresh()
    await runtime.stats.async_refresh()
    await manager.async_refresh_definitions(docker.data)
    await runtime.schedules.async_setup()

    host = docker.data.host
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={host_identifier(entry.entry_id)},
        entry_type=DeviceEntryType.SERVICE,
        manufacturer="Docker",
        model=host.os or "Docker Engine",
        name=f"Docker {host.name}",
        sw_version=host.version,
        hw_version=host.arch,
    )
    async_remove_stale_devices(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_create_background_task(
        hass, docker.async_watch_events(), f"{DOMAIN} docker events"
    )
    entry.async_create_background_task(
        hass, runtime.disk.async_refresh(), f"{DOMAIN} disk"
    )
    entry.async_create_background_task(
        hass, runtime.updates.async_refresh(), f"{DOMAIN} updates"
    )
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    entry.async_on_unload(
        docker.async_add_listener(lambda: async_update_app_devices(hass, entry))
    )

    # the app devices exist once the platforms are set up
    async_link_mqtt_devices(hass, entry)

    @callback
    def device_changed(event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        # an app announces its MQTT devices once it runs: link them as they come
        if event.data["action"] == "create" or "configuration_url" in event.data.get(
            "changes", {}
        ):
            async_link_mqtt_devices(hass, entry)

    entry.async_on_unload(
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, device_changed)
    )
    entry.async_on_unload(
        docker.async_add_listener(runtime.app_entities.async_poll_started)
    )

    async def refresh_definitions() -> None:
        if await manager.async_refresh_definitions(docker.data):
            runtime.app_entities.async_sync()
            async_link_mqtt_devices(hass, entry)
            if not runtime.read_only:
                await runtime.schedules.async_sync(docker.data)

    entry.async_on_unload(
        docker.async_add_listener(
            lambda: entry.async_create_background_task(
                hass, refresh_definitions(), f"{DOMAIN} definitions"
            )
        )
    )
    if not runtime.read_only:
        entry.async_create_background_task(
            hass, runtime.schedules.async_sync(docker.data), f"{DOMAIN} schedules"
        )

    _watch_early_starters(hass, entry)
    _watch_mqtt(hass, entry)

    _check_issues(hass, manager)

    await async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name="docker-apps-panel",
        sidebar_title="Apps",
        sidebar_icon="mdi:docker",
        module_url=f"{FRONTEND_URL}/docker-apps-panel.js?v={PANEL_VERSION}",
        require_admin=True,
    )
    return True


def _watch_early_starters(hass: HomeAssistant, entry: DockerAppsConfigEntry) -> None:
    """After each look at Docker (an event, or every minute): restart the apps
    that started before what they require was ready (a reboot). One check at a
    time; read-only mode changes nothing."""
    runtime = entry.runtime_data
    if runtime.read_only:
        return

    running = False

    async def check() -> None:
        nonlocal running
        try:
            if await runtime.manager.async_restart_early_starters(runtime.docker.data):
                await runtime.docker.async_request_refresh()
        finally:
            running = False

    @callback
    def changed() -> None:
        nonlocal running
        if not running and runtime.docker.data is not None:
            running = True
            entry.async_create_background_task(hass, check(), f"{DOMAIN} early starts")

    entry.async_on_unload(runtime.docker.async_add_listener(changed))


def _watch_mqtt(hass: HomeAssistant, entry: DockerAppsConfigEntry) -> None:
    """The MQTT integration's broker changed: the apps that use it get the new
    settings. Its options flow can save more than once: acted on after a pause."""
    runtime = entry.runtime_data
    if runtime.read_only:
        return

    cancel: list = []

    async def sync(_now) -> None:
        cancel.clear()
        changed = await runtime.manager.async_sync_mqtt(runtime.docker.data)
        if changed:
            await runtime.docker.async_request_refresh()

    @callback
    def entry_changed(change: ConfigEntryChange, changed: ConfigEntry) -> None:
        if changed.domain != "mqtt" or change != ConfigEntryChange.UPDATED:
            return

        for stop in cancel:
            stop()

        cancel[:] = [async_call_later(hass, MQTT_SYNC_DELAY, sync)]

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, entry_changed)
    )
    entry.async_on_unload(lambda: [stop() for stop in cancel])


async def _async_entry_updated(
    hass: HomeAssistant, entry: DockerAppsConfigEntry
) -> None:
    """Options changed: reload. Repositories changed: reload only the catalog."""
    runtime = entry.runtime_data
    if dict(entry.options) != runtime.options:
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return

    repositories = _repositories(entry)
    if {r.id for r in repositories} != set(runtime.catalog.repositories):
        await runtime.catalog.async_load(repositories)
        hass.async_create_task(runtime.updates.async_check_now(refresh_catalog=True))


def _check_issues(hass: HomeAssistant, manager: AppManager) -> None:
    for issue_id, path in (
        ("apps_root_not_mounted", manager.apps_root),
        ("data_root_not_mounted", manager.data_root),
    ):
        if manager.self_container_id and manager.paths.to_local(path) is None:
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=issue_id,
                translation_placeholders={"path": path},
            )
        else:
            ir.async_delete_issue(hass, DOMAIN, issue_id)

    if "hassio" in hass.config.components:
        ir.async_create_issue(
            hass,
            DOMAIN,
            "supervised",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="supervised",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, "supervised")


async def async_unload_entry(hass: HomeAssistant, entry: DockerAppsConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)

    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: DockerAppsConfigEntry) -> None:
    """Remove the repair issues of this integration."""
    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: DockerAppsConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow removing the device of an app that no longer exists."""
    if host_identifier(entry.entry_id) in device.identifiers:
        return False

    data = entry.runtime_data.docker.data
    if any(
        app_identifier(entry.entry_id, key) in device.identifiers for key in data.apps
    ):
        return False

    async_forget_app(entry, device)
    return True
