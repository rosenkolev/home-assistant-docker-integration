"""The `x-docker-apps` definition of an app, read from its compose file.

Top level: app info (for apps that are not from another store), the apps it
requires, MQTT, the HTTP poll and the entities. Per service: description,
`optional` and `enabled`. Every store parser and every installed app ends up with
an `AppDefinition`; a part that is wrong is left out with a problem, the rest
stays usable.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

import voluptuous as vol

from ._i18n import english, pick_translation, translations

KEY = "x-docker-apps"
PLATFORMS = ("sensor", "binary_sensor", "button", "number", "switch")
CONDITIONS = {"started": "service_started", "healthy": "service_healthy"}
MQTT_DEFAULTS = {
    "host": "MQTT_HOST",
    "port": "MQTT_PORT",
    "username": "MQTT_USERNAME",
    "password": "MQTT_PASSWORD",
}
MIN_INTERVAL = 5
MAX_STATE = 255
_DURATION = re.compile(r"^(\d+)\s*(s|m|h)?$")
_ENTITY_KEY = re.compile(r"^[a-z0-9_]{1,40}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def duration(value: Any) -> int:
    """Seconds, from 30, "30s", "5m" or "1h"."""
    match = _DURATION.match(str(value).strip()) if not isinstance(value, bool) else None
    if not match:
        raise vol.Invalid(f"'{value}' is not a duration like 30s, 5m or 1h")

    return int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2] or "s"]


def _path(value: Any) -> str:
    """A path on the app's own address."""
    text = str(value).strip()
    if not text.startswith("/") or text.startswith("//"):
        raise vol.Invalid(f"'{value}' is not a path starting with /")

    return text


def _below(low: str, high: str, message: str):
    def check(spec: dict) -> dict:
        if spec[low] >= spec[high]:
            raise vol.Invalid(message)

        return spec

    return check


def _host_port(value: str) -> str:
    if not 1 <= int(value.rsplit(":", 1)[1]) <= 65535:
        raise vol.Invalid(f"'{value}' has no port between 1 and 65535")

    return value


def _env_name(value: Any) -> str:
    text = str(value)
    if not _ENV_NAME.match(text):
        raise vol.Invalid(f"'{value}' is not a variable name")

    return text


def _body(value: Any) -> Any:
    """A JSON body; YAML reads unquoted on, off, yes and no as true or false,
    which as keys would reach the app as "true" or "false"."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise vol.Invalid(
                    f'key {key!r} is not text: quote it, for example "on"'
                )

            _body(item)
    elif isinstance(value, list):
        for item in value:
            _body(item)

    return value


def _text(value: Any) -> str:
    """Text; a text per language gives its English one (entity names and units
    are not translated)."""
    if isinstance(value, dict):
        value = english(value)

    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise vol.Invalid("must be text")

    return str(value)


def _number(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise vol.Invalid(f"'{value}' is not a number")

    return number


_TEXT = vol.All(_text, vol.Length(max=MAX_STATE))
_PORT = vol.All(vol.Coerce(int), vol.Range(1, 65535))
_COMMAND = vol.Schema(
    {
        vol.Required("path"): _path,
        # another port of the app than http.port (an own API, for example)
        vol.Optional("port"): _PORT,
        vol.Optional("method", default="POST"): vol.All(
            vol.Upper, vol.In(("GET", "POST", "PUT", "PATCH", "DELETE"))
        ),
        vol.Optional("body"): vol.All(
            vol.Any(dict, list, str, int, float, bool), _body
        ),
    }
)
_COMMON = {vol.Optional("name"): _TEXT, vol.Optional("icon"): _TEXT}
# entities that change something: `admin: true` lets only administrators use them
_CONTROL = {**_COMMON, vol.Optional("admin", default=False): bool}
_VALUE = vol.All(vol.Coerce(str), vol.Length(min=1, max=200))
_ENTITY_SCHEMAS = {
    "sensor": vol.Schema(
        {
            **_COMMON,
            vol.Required("platform"): "sensor",
            vol.Required("value"): _VALUE,
            vol.Optional("unit"): _TEXT,
            vol.Optional("device_class"): _TEXT,
            vol.Optional("state_class"): _TEXT,
        }
    ),
    "binary_sensor": vol.Schema(
        {
            **_COMMON,
            vol.Required("platform"): "binary_sensor",
            vol.Required("value"): _VALUE,
            vol.Optional("device_class"): _TEXT,
        }
    ),
    "button": vol.Schema(
        {
            **_CONTROL,
            vol.Required("platform"): "button",
            vol.Required("press"): _COMMAND,
        }
    ),
    "number": vol.All(
        vol.Schema(
            {
                **_CONTROL,
                vol.Required("platform"): "number",
                vol.Required("value"): _VALUE,
                vol.Required("set"): _COMMAND,
                vol.Optional("min", default=0): _number,
                vol.Optional("max", default=100): _number,
                vol.Optional("step", default=1): vol.All(
                    _number, vol.Range(min=0, min_included=False)
                ),
                vol.Optional("unit"): _TEXT,
            }
        ),
        _below("min", "max", "min must be below max"),
    ),
    "switch": vol.Schema(
        {
            **_CONTROL,
            vol.Required("platform"): "switch",
            vol.Required("value"): _VALUE,
            vol.Required("turn_on"): _COMMAND,
            vol.Required("turn_off"): _COMMAND,
        }
    ),
}
_HTTP = vol.All(
    vol.Schema(
        {
            vol.Optional("poll"): _path,
            vol.Optional("port"): _PORT,
            vol.Optional("interval", default=30): vol.All(
                duration, vol.Range(min=MIN_INTERVAL)
            ),
            vol.Optional("timeout"): vol.All(duration, vol.Range(min=1)),
        }
    ),
    # by default 10s, and shorter than a short interval
    lambda spec: {
        **spec,
        "timeout": spec.get("timeout") or min(10, spec["interval"] - 1),
    },
    _below("timeout", "interval", "timeout must be shorter than interval"),
)
_MQTT = vol.Any(
    vol.All(bool, lambda on: dict(MQTT_DEFAULTS) if on else None),  # mqtt: true
    vol.Schema(
        {
            vol.Optional(name, default=default): _env_name
            for name, default in MQTT_DEFAULTS.items()
        }
        | {vol.Optional("service"): vol.Coerce(str)}
    ),
)
_REQUIRE_APP = vol.Schema(
    {
        vol.Required("app"): vol.All(vol.Coerce(str), vol.Length(min=1)),
        vol.Optional("condition", default="started"): vol.In(CONDITIONS),
        vol.Optional("timeout", default=120): vol.All(duration, vol.Range(1, 1800)),
        vol.Optional("start", default=True): bool,
        # false: used when installed, else the app starts without it
        vol.Optional("required", default=True): bool,
    }
)
_REQUIRE_PORT = vol.Schema(
    {
        vol.Required("port"): vol.All(vol.Match(r"^[\w.-]+:\d{1,5}$"), _host_port),
        vol.Optional("timeout", default=60): vol.All(duration, vol.Range(1, 1800)),
    }
)


def _requirement(item: Any) -> dict:
    """An app or a port; checked by its key, so an error names the real problem."""
    if isinstance(item, dict) and "port" in item:
        return _REQUIRE_PORT(item)

    return _REQUIRE_APP(item)


_SERVICE = vol.Schema(
    {
        vol.Optional("description"): vol.Any(str, dict),
        vol.Optional("optional", default=False): bool,
        vol.Optional("enabled", default=True): bool,
    },
    extra=vol.ALLOW_EXTRA,  # keys of later features (schedules) don't break this one
)


@dataclass
class Command:
    path: str
    port: int | None = None
    method: str = "POST"
    body: Any = None


@dataclass
class EntityDefinition:
    key: str
    platform: str
    name: str | None = None
    icon: str | None = None
    value: str | None = None  # dot path in the polled JSON
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = None
    press: Command | None = None
    set: Command | None = None
    turn_on: Command | None = None
    turn_off: Command | None = None
    min: float = 0
    max: float = 100
    step: float = 1
    admin: bool = False  # only administrators may use it


@dataclass
class HttpDefinition:
    poll: str | None = None
    port: int | None = None
    interval: int = 30
    timeout: int = 10


@dataclass
class Requirement:
    app: str | None = None
    port: str | None = None  # host:port that must answer
    condition: str = "started"
    timeout: int = 120
    start: bool = True
    required: bool = True  # false: only when it is installed


@dataclass
class ServiceDefinition:
    description: str = ""  # English
    descriptions: dict[str, str] = field(default_factory=dict)  # other languages
    optional: bool = False
    enabled: bool = True
    # has compose profiles: off unless one is turned on (by the app, or turned off
    # by the user)
    profiles: bool = False

    def text(self, language: str | None = None) -> str:
        """The description in a Home Assistant language, else in English."""
        return pick_translation(self.descriptions, language) or self.description


@dataclass
class AppDefinition:
    info: dict[str, Any] = field(default_factory=dict)
    services: dict[str, ServiceDefinition] = field(default_factory=dict)
    requires: list[Requirement] = field(default_factory=list)
    mqtt: dict[str, str] | None = None
    http: HttpDefinition | None = None
    entities: dict[str, EntityDefinition] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    def ports(self) -> set[int]:
        """The ports its entities call, other than the app's web port."""
        commands = [
            c
            for e in self.entities.values()
            for c in (e.press, e.set, e.turn_on, e.turn_off)
            if c is not None
        ]
        return {
            port
            for port in (
                self.http.port if self.http else None,
                *(c.port for c in commands),
            )
            if port
        }


def _command(spec: dict | None) -> Command | None:
    return Command(**spec) if spec else None


def _error(where: str, err: vol.Invalid) -> str:
    return f"{where}: {err}"


def parse_definition(compose: Any) -> AppDefinition:
    """The definition of a compose file (a parsed dict); never raises."""
    definition = AppDefinition()
    if not isinstance(compose, dict):
        return definition

    top = compose.get(KEY)
    top = top if isinstance(top, dict) else {}
    definition.info = {
        k: v
        for k, v in top.items()
        if k not in ("requires", "mqtt", "http", "entities")
    }

    services = compose.get("services")
    for name, spec in (services if isinstance(services, dict) else {}).items():
        spec = spec if isinstance(spec, dict) else {}
        own = spec.get(KEY)
        try:
            service = _SERVICE(own if isinstance(own, dict) else {})
        except vol.Invalid as err:
            definition.problems.append(_error(f"services.{name}", err))
            service = _SERVICE({})

        if service["enabled"] is False and not service["optional"]:
            definition.problems.append(
                f"services.{name}: a service that is not optional can't be off"
            )
            service["enabled"] = True

        profiled = bool(spec.get("profiles"))
        definition.services[str(name)] = ServiceDefinition(
            description=english(service.get("description")),
            descriptions=translations(service.get("description")),
            # a profile makes a service optional and off, as in compose
            optional=service["optional"] or profiled,
            enabled=service["enabled"] and not profiled,
            profiles=profiled,
        )

    requires = top.get("requires") or []
    for index, item in enumerate(
        requires if isinstance(requires, list) else [requires]
    ):
        try:
            definition.requires.append(Requirement(**_requirement(item)))
        except (vol.Invalid, TypeError) as err:
            definition.problems.append(f"requires[{index}]: {err}")

    if "mqtt" in top:
        try:
            definition.mqtt = _MQTT(top["mqtt"])
        except vol.Invalid as err:
            definition.problems.append(_error("mqtt", err))

    if "http" in top:
        try:
            definition.http = HttpDefinition(**_HTTP(top["http"] or {}))
        except vol.Invalid as err:
            definition.problems.append(_error("http", err))

    entities = top.get("entities") or {}
    if not isinstance(entities, dict):
        definition.problems.append("entities: must be a mapping of key: entity")
        entities = {}

    for key, spec in entities.items():
        key = str(key)
        where = f"entities.{key}"
        if not _ENTITY_KEY.match(key):
            definition.problems.append(f"{where}: use a-z, 0-9 and _ in the key")
            continue

        platform = spec.get("platform") if isinstance(spec, dict) else None
        if not isinstance(platform, str) or platform not in _ENTITY_SCHEMAS:
            definition.problems.append(
                f"{where}: platform must be one of {', '.join(PLATFORMS)}"
            )
            continue

        try:
            checked = _ENTITY_SCHEMAS[platform](spec)
        except vol.Invalid as err:
            definition.problems.append(_error(where, err))
            continue

        if "value" in checked and not (definition.http and definition.http.poll):
            definition.problems.append(f"{where}: a value needs `http.poll`")
            continue

        definition.entities[key] = EntityDefinition(
            key=key,
            **{
                k: _command(v) if k in ("press", "set", "turn_on", "turn_off") else v
                for k, v in checked.items()
            },
        )

    if definition.entities and definition.http is None:
        # buttons alone need no poll, but the http block names the port
        definition.http = HttpDefinition()

    return definition


def value_at(data: Any, path: str) -> Any:
    """The value at a dot path (`status.devices.0.name`); None when missing."""
    for part in path.split("."):
        if isinstance(data, dict):
            data = data.get(part)
        elif isinstance(data, list) and part.lstrip("-").isdigit():
            index = int(part)
            data = data[index] if -len(data) <= index < len(data) else None
        else:
            return None

        if data is None:
            return None

    return data


def render_body(body: Any, value: Any = None) -> Any:
    """The body of a command, with `{value}` filled in. A string that is only
    `{value}` becomes the value itself, so numbers stay numbers in JSON."""
    if isinstance(body, dict):
        return {k: render_body(v, value) for k, v in body.items()}

    if isinstance(body, list):
        return [render_body(v, value) for v in body]

    if isinstance(body, str) and value is not None:
        if body == "{value}":
            return value

        return body.replace("{value}", str(value))

    return body


def requirement_loops(requires: dict[str, list[str]]) -> list[str]:
    """Apps that require themselves through others (A needs B, B needs A)."""
    looping = []

    def reaches(start: str, target: str, seen: set[str]) -> bool:
        for nxt in requires.get(start, []):
            if nxt == target:
                return True

            if nxt not in seen:
                seen.add(nxt)
                if reaches(nxt, target, seen):
                    return True

        return False

    for app in requires:
        if reaches(app, app, set()):
            looping.append(app)

    return sorted(looping)
