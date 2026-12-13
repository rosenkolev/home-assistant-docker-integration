"""Entities an app declares in `x-docker-apps.entities`, over its HTTP API.

One poll per app (`http.poll`) feeds its sensors, binary sensors, numbers and
switches; buttons, numbers and switches send one request to the app and poll again.
Requests only go to the app's own web port, at the address Home Assistant reaches
the Docker host by. The poll waits while the app is stopped: its entities are then
unavailable.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.button import ButtonEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.components.sensor.const import (
    DEVICE_CLASS_UNITS,
    NON_NUMERIC_DEVICE_CLASSES,
)
from homeassistant.components.switch import SwitchEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from ._access import approved_ports
from ._definition import (
    MAX_STATE,
    AppDefinition,
    Command,
    EntityDefinition,
    render_body,
    value_at,
)
from .const import _LOGGER, DOMAIN
from .entity import app_device_info, app_unique_id, app_web

if TYPE_CHECKING:
    from .coordinator import DockerAppsConfigEntry

# the polled answer is JSON for a few entities: more is refused
MAX_RESPONSE = 1024 * 1024
# seconds between polls of an app that just started, until it answers
START_POLLS = (0, 2, 5, 10, 20, 30)
UNIQUE_MARK = "_def_"
FALSE_TEXTS = {"", "0", "false", "off", "no", "none", "null"}
COMMAND_PLATFORMS = {Platform.BUTTON, Platform.NUMBER, Platform.SWITCH}


def unique_id(entry_id: str, app_key: str, key: str) -> str:
    return app_unique_id(entry_id, app_key, f"{UNIQUE_MARK.strip('_')}_{key}")


def is_on(value: Any) -> bool | None:
    """True for true, a number other than 0, or a text other than off/false/0."""
    if value is None:
        return None

    if isinstance(value, str):
        return value.strip().lower() not in FALSE_TEXTS

    return bool(value)


def as_text(value: Any) -> str | None:
    if value is None:
        return None

    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:MAX_STATE]


def as_timestamp(value: Any) -> datetime | None:
    """A time from an app: ISO text, or seconds since 1970. Home Assistant wants
    it with a time zone; one without is taken as UTC."""
    if isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        try:
            return dt_util.utc_from_timestamp(value)
        except (OverflowError, OSError, ValueError):
            return None

    parsed = dt_util.parse_datetime(str(value))
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)

    return parsed


def check_entity(entity: EntityDefinition) -> str | None:
    """Why Home Assistant would refuse the entity: classes and units that don't
    fit. Checked before it is added, so the other entities still come."""
    if entity.platform == "sensor":
        try:
            device_class = (
                SensorDeviceClass(entity.device_class) if entity.device_class else None
            )
            if entity.state_class:
                SensorStateClass(entity.state_class)
        except ValueError as err:
            return str(err)

        units = DEVICE_CLASS_UNITS.get(device_class) if device_class else None
        if units is not None and entity.unit not in units:
            return f"unit {entity.unit} doesn't fit device class {entity.device_class}"

    if entity.platform == "binary_sensor" and entity.device_class:
        try:
            BinarySensorDeviceClass(entity.device_class)
        except ValueError as err:
            return str(err)

    return None


class AppHttp:
    """The HTTP side of one app: its address, its poll and its commands."""

    def __init__(
        self, hass: HomeAssistant, entry: DockerAppsConfigEntry, app_key: str
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.app_key = app_key
        self.definition = AppDefinition()
        self.coordinator: DataUpdateCoordinator | None = None
        self.was_running = False

    @property
    def runtime(self):
        return self.entry.runtime_data

    def running(self) -> bool:
        return any(
            c.running for c in self.runtime.docker.data.app_containers(self.app_key)
        )

    def allowed_ports(self) -> set[int] | None:
        """The host ports the app's entities may call: the ports its containers
        publish, and for a store app the ones the user allowed on install; None
        (any) for an app the user wrote. Only TCP ports: the calls are HTTP over
        TCP, and a UDP port of the app says nothing about the TCP port of the same
        number (that may be another service of the host)."""
        store = self.runtime.manager.get(self.app_key).store
        if not store:
            return None

        own = {
            int(host)
            for c in self.runtime.docker.data.app_containers(self.app_key)
            for mapping in c.ports
            if mapping.endswith("/tcp") and (host := mapping.split(":", 1)[0]).isdigit()
        }
        return own | approved_ports(store.get("access") or [])

    def url(self, command: Command) -> str:
        """The address of a command on the Docker host, as Home Assistant reaches
        it: its own port, else `http.port`, else the app's web port."""
        http = self.definition.http
        app = self.runtime.docker.data.apps.get(self.app_key)
        web = app_web(self.runtime, app) if app else None
        port = command.port or (http.port if http else None) or (web and int(web[0]))
        if not port:
            raise HomeAssistantError(f"{self.app_key} has no port to call")

        allowed = self.allowed_ports()
        if allowed is not None and port not in allowed:
            # the app doesn't publish it and the user didn't allow it on install
            raise HomeAssistantError(
                f"{self.app_key} may not call port {port}: allow it with the app's "
                "host access (install or update)"
            )

        return f"http://{docker_host(self.runtime)}:{port}{command.path}"

    async def async_request(self, command: Command, value: Any = None) -> Any:
        timeout = self.definition.http.timeout if self.definition.http else 10
        session = async_get_clientsession(self.hass)
        try:
            async with (
                asyncio.timeout(timeout),
                session.request(
                    command.method,
                    self.url(command),
                    json=render_body(command.body, value),
                    allow_redirects=False,
                    # a connection kept from the last poll may be closed by the
                    # app meanwhile ("Server disconnected"); a few requests a
                    # minute don't need it
                    headers={"Connection": "close"},
                ) as resp,
            ):
                if resp.status >= 400:
                    raise HomeAssistantError(
                        f"{self.app_key} answered {resp.status} to {command.path}"
                    )

                if resp.content_length and resp.content_length > MAX_RESPONSE:
                    raise HomeAssistantError(f"{self.app_key}: answer too big")

                raw = b""
                # read() returns what has arrived so far: read to the end, at most
                # MAX_RESPONSE
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    raw += chunk
                    if len(raw) > MAX_RESPONSE:
                        break
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(f"{self.app_key} doesn't answer: {err}") from err

        if len(raw) > MAX_RESPONSE:
            raise HomeAssistantError(f"{self.app_key}: answer too big")

        try:
            return json.loads(raw.decode("utf-8", "replace")) if raw else None
        except ValueError:
            return raw.decode("utf-8", "replace")

    async def async_poll(self) -> Any:
        if not self.running():
            # a stopped app is no error: its entities are unavailable meanwhile
            return None

        try:
            return await self.async_request(
                Command(path=self.definition.http.poll, method="GET")
            )
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err

    async def async_command(self, command: Command, value: Any = None) -> None:
        if not self.running():
            raise HomeAssistantError(f"{self.app_key} is stopped")

        await self.async_request(command, value)
        if self.coordinator:
            # at once: a debounced refresh would show the old value for 10s
            # after a second command
            await self.coordinator.async_refresh()

    async def async_poll_after_start(self) -> None:
        """Poll an app that just started until it answers: right after its start
        it may not listen yet, and the next poll would come only after the
        interval (which can be an hour)."""
        for delay in START_POLLS:
            await asyncio.sleep(delay)
            if self.coordinator is None or not self.running():
                return

            await self.coordinator.async_refresh()
            if self.coordinator.last_update_success:
                return

    def configure(self, definition: AppDefinition) -> None:
        """Use a new definition; the poll is made or changed to match."""
        self.definition = definition
        http = definition.http
        if not (http and http.poll):
            self.coordinator = None
            return

        interval = timedelta(seconds=http.interval)
        if self.coordinator is None:
            self.coordinator = DataUpdateCoordinator(
                self.hass,
                _LOGGER,
                config_entry=self.entry,
                name=f"{DOMAIN}_{self.app_key}_http",
                update_interval=interval,
                update_method=self.async_poll,
            )
        else:
            self.coordinator.update_interval = interval


def docker_host(runtime) -> str:
    """The Docker host as seen from Home Assistant: itself on the host network,
    else the gateway of its network; outside Docker, the host of the Docker URL."""
    inspect = runtime.manager.self_inspect
    if inspect:
        if (inspect.get("HostConfig") or {}).get("NetworkMode") == "host":
            return "127.0.0.1"

        networks = (inspect.get("NetworkSettings") or {}).get("Networks") or {}
        for network in networks.values():
            if gateway := (network or {}).get("Gateway"):
                return gateway

    url = getattr(runtime.client, "url", "") or ""
    if url.startswith(("tcp://", "http://", "https://")):
        return urlparse(url.replace("tcp://", "http://", 1)).hostname or "127.0.0.1"

    return "127.0.0.1"


class AppEntities:
    """Adds, changes and removes the declared entities of every app."""

    def __init__(self, hass: HomeAssistant, entry: DockerAppsConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.apps: dict[str, AppHttp] = {}
        # platform: its add callback
        self._adders: dict[Platform, Callable[[list[Entity]], None]] = {}
        # unique id: (app key, definition, entity)
        self._added: dict[str, tuple[str, EntityDefinition, Entity]] = {}
        self._warned: set[tuple[str, str, str]] = set()

    @callback
    def register(self, platform: Platform, add: Callable[[list[Entity]], None]) -> None:
        self._adders[platform] = add
        self.async_sync()

    @callback
    def async_poll_started(self) -> None:
        """Poll an app that just started: a poll while it was stopped left its
        entities without values until the next interval (which can be an hour)."""
        for http in self.apps.values():
            running = http.running()
            if running and not http.was_running and http.coordinator is not None:
                self.entry.async_create_background_task(
                    self.hass, http.async_poll_after_start(), f"{DOMAIN} poll"
                )

            http.was_running = running

    @callback
    def async_sync(self) -> None:
        """Match the entities to the definitions of the installed apps."""
        runtime = self.entry.runtime_data
        wanted: dict[str, tuple[str, EntityDefinition]] = {}
        # also the ones left out for now (read-only, a class that doesn't fit):
        # their registry entries stay, with the user's names and areas
        declared: dict[str, str] = {}  # unique id: platform
        for app_key, definition in runtime.manager.definitions.items():
            http = self.apps.get(app_key)
            if definition.entities and http is None:
                http = self.apps[app_key] = AppHttp(self.hass, self.entry, app_key)

            if http is None:
                continue

            had_poll = http.coordinator is not None
            http.configure(definition)
            if http.coordinator is not None and not had_poll:
                self.entry.async_create_background_task(
                    self.hass, http.coordinator.async_refresh(), f"{DOMAIN} poll"
                )

            for key, entity in definition.entities.items():
                declared[unique_id(self.entry.entry_id, app_key, key)] = entity.platform
                if runtime.read_only and Platform(entity.platform) in COMMAND_PLATFORMS:
                    continue

                if problem := check_entity(entity):
                    # once, not on every sync
                    if (app_key, key, problem) not in self._warned:
                        self._warned.add((app_key, key, problem))
                        _LOGGER.warning(
                            "%s: entity %s left out: %s", app_key, key, problem
                        )

                    continue

                wanted[unique_id(self.entry.entry_id, app_key, key)] = (app_key, entity)

        for app_key in set(self.apps) - set(runtime.manager.definitions):
            self.apps.pop(app_key)

        registry = er.async_get(self.hass)
        # a mistake in an app's entities or http block drops those entities from
        # its definition: they are left out, not removed, so fixing the mistake
        # brings them back with the user's names, areas and settings
        known = {
            key
            for key, definition in runtime.manager.definitions.items()
            if not any(p.startswith(("entities", "http")) for p in definition.problems)
        }
        for uid, (app_key, old, entity) in list(self._added.items()):
            new = wanted.get(uid, (None, None))[1]
            if new == old:
                continue

            if new is not None and new.platform == old.platform:
                # the same entity, with a new name, unit or command
                entity.apply(new)
                self._added[uid] = (app_key, new, entity)
                if entity.hass is not None:
                    entity.async_write_ha_state()

                continue

            self._added.pop(uid)
            # handed to Home Assistant but not added yet: it removes itself then
            entity.dropped = True
            if app_key in known and declared.get(uid) != old.platform:
                # its key is gone, or it is on another platform now (added below)
                if entity_id := registry.async_get_entity_id(old.platform, DOMAIN, uid):
                    registry.async_remove(entity_id)
            elif entity.hass is not None:
                # left out for now (the app is gone for a moment, read-only, a
                # class that doesn't fit): kept in the registry with the user's
                # names and areas, for when it comes back. A removed app's device
                # goes with its entities.
                self.hass.async_create_task(entity.async_remove())

        self._remove_orphans(registry, declared, known)

        new: dict[Platform, list[Entity]] = {}
        for uid, (app_key, entity_def) in wanted.items():
            platform = Platform(entity_def.platform)
            if uid in self._added or platform not in self._adders:
                continue

            entity = ENTITY_CLASSES[platform](self.apps[app_key], entity_def, uid)
            self._added[uid] = (app_key, entity_def, entity)
            new.setdefault(platform, []).append(entity)

        for platform, entities in new.items():
            self._adders[platform](entities)

    def _remove_orphans(
        self, registry: er.EntityRegistry, declared: dict[str, str], apps: set[str]
    ) -> None:
        """Declared entities in the registry that their app no longer declares (or
        declares on another platform), also ones left while Home Assistant was
        stopped. Only apps whose files were read count: one not read yet keeps
        its entities."""
        if len(self._adders) < len(ENTITY_CLASSES):
            return  # not every platform is set up yet

        prefixes = tuple(unique_id(self.entry.entry_id, app, "") for app in apps)
        for entry in er.async_entries_for_config_entry(registry, self.entry.entry_id):
            # the integration's own entities have translation keys
            if (
                entry.translation_key is None
                and entry.unique_id.startswith(prefixes)
                and declared.get(entry.unique_id) != entry.domain
            ):
                registry.async_remove(entry.entity_id)


class DeclaredEntity(Entity):
    """Base of declared entities: named and placed by the definition."""

    _attr_has_entity_name = True
    dropped = False  # no longer declared: removed once Home Assistant added it

    def __init__(self, http: AppHttp, entity: EntityDefinition, uid: str) -> None:
        self.http = http
        self._attr_unique_id = uid
        app = http.runtime.docker.data.apps.get(http.app_key)
        if app is not None:
            self._attr_device_info = app_device_info(http.hass, http.entry, app)

        self.apply(entity)

    def apply(self, entity: EntityDefinition) -> None:
        """Take the attributes of a (new) declaration of this entity."""
        self.entity_def = entity
        self._attr_name = entity.name or entity.key.replace("_", " ").capitalize()
        self._attr_icon = entity.icon

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.dropped:
            self.hass.async_create_task(self.async_remove())
            return

        # available follows the app: it starts and stops with Docker events
        self.async_on_remove(
            self.http.runtime.docker.async_add_listener(self.async_write_ha_state)
        )

    @property
    def available(self) -> bool:
        return self.http.running()

    async def _async_command(self, command: Command, value: Any = None) -> None:
        """Send the command; an entity marked `admin: true` only for
        administrators. Calls with no user (automations, scripts) are allowed,
        as only administrators make them."""
        context = self._context
        if self.entity_def.admin and context is not None and context.user_id:
            user = await self.hass.auth.async_get_user(context.user_id)
            if user is None or not user.is_admin:
                raise Unauthorized(context=context)

        await self.http.async_command(command, value)

    def _value(self) -> Any:
        coordinator = self.http.coordinator
        if coordinator is None or coordinator.data is None:
            return None

        return value_at(coordinator.data, self.entity_def.value)


class PolledEntity(DeclaredEntity, CoordinatorEntity):
    def __init__(self, http: AppHttp, entity: EntityDefinition, uid: str) -> None:
        CoordinatorEntity.__init__(self, http.coordinator)
        DeclaredEntity.__init__(self, http, entity, uid)

    @property
    def available(self) -> bool:
        return self.http.running() and self.coordinator.last_update_success


class DeclaredSensor(PolledEntity, SensorEntity):
    def apply(self, entity: EntityDefinition) -> None:
        super().apply(entity)
        self._attr_native_unit_of_measurement = entity.unit
        self._attr_device_class = (
            SensorDeviceClass(entity.device_class) if entity.device_class else None
        )
        self._attr_state_class = (
            SensorStateClass(entity.state_class) if entity.state_class else None
        )

    @property
    def native_value(self) -> Any:
        value = self._value()
        if value is None:
            return None

        if self.device_class == SensorDeviceClass.TIMESTAMP:
            return as_timestamp(value)

        if self.device_class == SensorDeviceClass.DATE:
            return dt_util.parse_date(str(value)[:10])

        if self.device_class not in NON_NUMERIC_DEVICE_CLASSES and (
            self.device_class or self.state_class or self.native_unit_of_measurement
        ):
            # Home Assistant expects a number: a text would fail every update
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        return as_text(value)


class DeclaredBinarySensor(PolledEntity, BinarySensorEntity):
    def apply(self, entity: EntityDefinition) -> None:
        super().apply(entity)
        self._attr_device_class = (
            BinarySensorDeviceClass(entity.device_class)
            if entity.device_class
            else None
        )

    @property
    def is_on(self) -> bool | None:
        return is_on(self._value())


class DeclaredButton(DeclaredEntity, ButtonEntity):
    async def async_press(self) -> None:
        await self._async_command(self.entity_def.press)


class DeclaredNumber(PolledEntity, NumberEntity):
    _attr_mode = NumberMode.AUTO

    def apply(self, entity: EntityDefinition) -> None:
        super().apply(entity)
        self._attr_native_min_value = entity.min
        self._attr_native_max_value = entity.max
        self._attr_native_step = entity.step
        self._attr_native_unit_of_measurement = entity.unit

    @property
    def native_value(self) -> float | None:
        try:
            return float(self._value())
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        # whole steps are sent as whole numbers: 40, not 40.0
        number = int(value) if float(self.entity_def.step).is_integer() else value
        await self._async_command(self.entity_def.set, number)


class DeclaredSwitch(PolledEntity, SwitchEntity):
    @property
    def is_on(self) -> bool | None:
        return is_on(self._value())

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_command(self.entity_def.turn_on)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_command(self.entity_def.turn_off)


ENTITY_CLASSES: dict[Platform, type[DeclaredEntity]] = {
    Platform.SENSOR: DeclaredSensor,
    Platform.BINARY_SENSOR: DeclaredBinarySensor,
    Platform.BUTTON: DeclaredButton,
    Platform.NUMBER: DeclaredNumber,
    Platform.SWITCH: DeclaredSwitch,
}
