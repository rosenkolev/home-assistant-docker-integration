"""Base entities: one device per Docker host and one per app (no device per container)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from ._docker_client import DockerError
from ._models import AppInfo, DockerData
from .apps import AppError
from .const import DOMAIN
from .coordinator import DockerAppsConfigEntry, DockerAppsRuntime


def host_identifier(entry_id: str) -> tuple[str, str]:
    return (DOMAIN, entry_id)


def app_identifier(entry_id: str, app_key: str) -> tuple[str, str]:
    return (DOMAIN, f"{entry_id}_{app_key}")


def app_unique_id(entry_id: str, app_key: str, key: str) -> str:
    return f"{entry_id}_{app_key}_{key}"


def app_web(runtime: DockerAppsRuntime, app: AppInfo) -> tuple[str, str, str] | None:
    """Port, path and scheme of the app web UI.

    For a store app, the host port published for its web container port, else the
    store port; a store app without one has no web UI (a broker, a database). For
    other apps, the first published TCP port.
    """
    settings = runtime.manager.get(app.key)
    store = settings.store or {}
    target, scheme = store.get("web_target"), store.get("web_scheme")
    # installed before the web port was stored: take it from the catalog
    if (
        store
        and "web_target" not in store
        and (listed := runtime.catalog.apps.get(settings.store_app_id))
    ):
        target, scheme = listed.web_target, listed.web_scheme

    mappings = [
        mapping.removesuffix("/tcp").split(":", 1)
        for container in runtime.docker.data.app_containers(app.key)
        for mapping in container.ports
        if mapping.endswith("/tcp")
    ]
    port = next(
        (host for host, inner in mappings if target and inner == str(target)), None
    )
    if store:
        port = port or store.get("web_port")
    else:
        port = next((host for host, _ in mappings), None)

    if not port:
        return None

    return str(port), store.get("web_path") or "/", scheme or "http"


def app_web_url(
    hass: HomeAssistant, entry: DockerAppsConfigEntry, app: AppInfo
) -> str | None:
    """Web UI on the host Home Assistant is reached at (for the device Visit link).

    The panel builds its own link from the browser address instead, because the
    address Home Assistant knows itself by can be a Docker-internal one.
    """
    if (web := app_web(entry.runtime_data, app)) is None:
        return None

    try:
        host = urlparse(get_url(hass, allow_external=False)).hostname
    except NoURLAvailableError:
        host = None

    return f"{web[2]}://{host or 'localhost'}:{web[0]}{web[1]}"


def app_device_info(
    hass: HomeAssistant, entry: DockerAppsConfigEntry, app: AppInfo
) -> DeviceInfo:
    # built in one go and never read: it is a dict in older Home Assistant and a
    # dataclass in newer
    info: dict[str, Any] = {
        "identifiers": {app_identifier(entry.entry_id, app.key)},
        "manufacturer": "Docker Apps",
        "model": "Compose app" if app.is_compose else "Container",
        **_changing_device_info(hass, entry, app),
    }
    host = dr.async_get(hass).async_get_device_by_identifier(
        host_identifier(entry.entry_id), entry.entry_id
    )
    if host is not None:
        info["via_device_id"] = host.id

    return DeviceInfo(**info)


def _changing_device_info(
    hass: HomeAssistant, entry: DockerAppsConfigEntry, app: AppInfo
) -> dict[str, str | None]:
    """What can change on the device of an app."""
    runtime = entry.runtime_data
    return {
        "name": runtime.manager.display_name(app),
        "sw_version": runtime.manager.display_version(app, runtime.docker.data),
        "configuration_url": app_web_url(hass, entry, app),
    }


@callback
def async_remove_stale_devices(
    hass: HomeAssistant, entry: DockerAppsConfigEntry
) -> None:
    """Remove the devices (and their entities) of apps that no longer exist."""
    registry = dr.async_get(hass)
    keep = {host_identifier(entry.entry_id)} | {
        app_identifier(entry.entry_id, key)
        for key in entry.runtime_data.docker.data.apps
    }
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if not device.identifiers & keep:
            registry.async_remove_device(device.id)
            async_forget_app(entry, device)


@callback
def async_forget_app(entry: DockerAppsConfigEntry, device: dr.DeviceEntry) -> None:
    """Let the platforms add entities again if an app with this key comes back."""
    prefix = f"{entry.entry_id}_"
    for domain, identifier in device.identifiers:
        if domain == DOMAIN and identifier.startswith(prefix):
            for listener in entry.runtime_data.app_removed:
                listener(identifier.removeprefix(prefix))


@callback
def async_update_app_devices(hass: HomeAssistant, entry: DockerAppsConfigEntry) -> None:
    """Keep the name, version and web link of app devices current."""
    registry = dr.async_get(hass)
    for app in entry.runtime_data.docker.data.apps.values():
        device = registry.async_get_device_by_identifier(
            app_identifier(entry.entry_id, app.key), entry.entry_id
        )
        if device is None:
            continue

        changes = {
            key: value
            for key, value in _changing_device_info(hass, entry, app).items()
            if getattr(device, key) != value
        }
        if changes:
            registry.async_update_device(device.id, **changes)

    # an app's web port can change, or its device was only just added
    async_link_mqtt_devices(hass, entry)


def _url_port(url: str | None) -> int | None:
    try:
        return urlparse(url).port if url else None
    except ValueError:
        return None


@callback
def async_link_mqtt_devices(hass: HomeAssistant, entry: DockerAppsConfigEntry) -> None:
    """Show the MQTT devices an app announces as connected via the app's device.

    Only apps that use MQTT (`mqtt` in x-docker-apps), and only MQTT devices that
    are not connected via another device: the ones whose web link is the app's web
    port. Devices the app connects via them (a TV via its HDMI gateway) follow.
    MQTT discovery keeps the link, as it sets `via_device` only when the app sends
    one.
    """
    runtime = entry.runtime_data
    registry = dr.async_get(hass)
    by_port: dict[int, str] = {}
    for app in runtime.docker.data.apps.values():
        definition = runtime.manager.definitions.get(app.key)
        if definition is None or not definition.mqtt:
            continue

        web = app_web(runtime, app)
        device = registry.async_get_device_by_identifier(
            app_identifier(entry.entry_id, app.key), entry.entry_id
        )
        if web and device:
            by_port[int(web[0])] = device.id

    if not by_port:
        return

    for mqtt_entry in hass.config_entries.async_entries("mqtt"):
        for device in dr.async_entries_for_config_entry(registry, mqtt_entry.entry_id):
            if device.via_device_id is None and (
                app_device := by_port.get(_url_port(device.configuration_url))
            ):
                registry.async_update_device(device.id, via_device_id=app_device)


def connected_devices(registry: dr.DeviceRegistry) -> dict[str, list[str]]:
    """The devices connected via each device."""
    children: dict[str, list[str]] = {}
    for item in registry.devices:
        # newer Home Assistant iterates the entries, older the device ids
        device = registry.async_get(item) if isinstance(item, str) else item
        if device and device.via_device_id:
            children.setdefault(device.via_device_id, []).append(device.id)

    return children


def device_tree(children: dict[str, list[str]], device_id: str) -> list[str]:
    """A device and the devices connected via it, at any depth."""
    found = [device_id]
    for current in found:
        found.extend(c for c in children.get(current, ()) if c not in found)

    return found


class HostEntity(CoordinatorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry: DockerAppsConfigEntry, key: str):
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_host_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={host_identifier(entry.entry_id)}
        )


class AppEntity(CoordinatorEntity):
    """Entity of one app, on the app device."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator, entry: DockerAppsConfigEntry, app_key: str, key: str
    ):
        super().__init__(coordinator)
        self.runtime: DockerAppsRuntime = entry.runtime_data
        self.app_key = app_key
        self._attr_unique_id = app_unique_id(entry.entry_id, app_key, key)
        self._attr_translation_key = key
        app = self.runtime.docker.data.apps[app_key]
        self._attr_device_info = app_device_info(coordinator.hass, entry, app)

    @property
    def docker_data(self) -> DockerData:
        return self.runtime.docker.data

    @property
    def app(self) -> AppInfo | None:
        return self.docker_data.apps.get(self.app_key)

    @property
    def available(self) -> bool:
        return self.runtime.docker.last_update_success and self.app is not None

    async def _async_app_action(self, action: str) -> None:
        """Start, stop or restart all containers of the app. Admins only, like the
        panel and the actions: HA lets every user control every entity. Calls with
        no user (an automation or script) are allowed, as only admins make them."""
        context = self._context
        if context is not None and context.user_id is not None:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=context)

        try:
            await self.runtime.manager.async_app_action(
                self.app_key, self.docker_data, action
            )
        except (AppError, DockerError) as err:
            raise HomeAssistantError(str(err)) from err

        await self.runtime.docker.async_refresh()


@callback
def async_add_app_entities(
    entry: DockerAppsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[str], list],
) -> None:
    """Add entities for every app now and whenever a new app shows up."""
    added: set[str] = set()
    runtime = entry.runtime_data

    @callback
    def add_new() -> None:
        new = runtime.docker.data.apps.keys() - added
        added.update(new)
        if entities := [e for key in new for e in factory(key)]:
            async_add_entities(entities)

    add_new()
    entry.async_on_unload(runtime.docker.async_add_listener(add_new))
    runtime.app_removed.append(added.discard)
