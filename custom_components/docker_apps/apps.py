"""App lifecycle: managed state, update checks, updates, rollback, store installs."""

# cspell:words clickhouse keydb opensearch pgvecto REUSEADDR

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
import socket
import time
from collections.abc import Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath

import yaml
from aiohttp import ClientError
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ._access import check_store_files, host_access
from ._compose import (
    ComposeDumper,
    ComposeEngine,
    ComposeError,
    ComposeModel,
    Reset,
    as_mapping,
    depends_on,
    interpolate,
    is_bind_source,
    load_model,
    load_yaml,
    merge,
    parse_env_file,
    required_dependencies,
    split_volume,
    start_order,
    untag,
)
from ._compose_file import parse_services, update_service_tag
from ._definition import KEY as DEFINITION_KEY
from ._definition import (
    OFF_PROFILE,
    AppDefinition,
    Requirement,
    parse_definition,
    requirement_loops,
)
from ._docker_client import DockerClient, DockerError, health_from_status
from ._i18n import english, pick_translation, translations
from ._models import (
    LABEL_HELPER,
    LABEL_PROJECT,
    LABEL_SERVICE,
    AppInfo,
    DockerData,
    split_image,
)
from ._paths import (
    PathMap,
    copy_file,
    is_private,
    read_text,
    remove_file,
    remove_tree,
    set_owner,
    write_text,
)
from ._registry import RegistryClient, RegistryError
from ._release_notes import release_notes
from ._selfupdate import RESULT_FILE, UP_TIMEOUT, async_start_self_update
from ._store import (
    StoreApp,
    StoreVariable,
    check_env,
    compare_releases,
    format_env,
    name_problem,
    published_ports,
    render_app,
    render_files,
    safe_id,
)
from ._variants import (
    PROBE_MASKED_PATHS,
    PROBE_SCRIPT,
    choose_variant,
    hardware_facts,
    probe_found_device,
    stopped_variants,
    variant_info,
)
from ._versions import is_floating, newest_tag, parse_tag, short_digest
from ._yaml import safe_load
from .const import _LOGGER, DOMAIN

STORAGE_VERSION = 1
HISTORY_KEEP = 6
HEALTH_TIMEOUT = 300
# a service that crashes right after its start looks fine for a moment
STEADY_TIME = 5
# how long the running Home Assistant waits for the outcome of its own update
SELF_UPDATE_WATCH = UP_TIMEOUT + 300
META_DIR = ".docker-apps"
OVERRIDE_FILE = "compose.override.yaml"
OVERRIDE_HEADER = "# Your changes to this app. Kept across updates.\n"
# Data stores: a new major version needs a manual upgrade, so it holds app updates.
DATABASE_IMAGES = (
    "postgres",
    "pgvecto",
    "vectorchord",
    "mysql",
    "mariadb",
    "mongo",
    "elasticsearch",
    "opensearch",
    "influxdb",
    "clickhouse",
)
# Caches: not updated on their own, but updated with the app when it needs them.
CACHE_IMAGES = ("redis", "valkey", "memcached", "keydb", "dragonfly")
DEFAULT_UNTRACKED = DATABASE_IMAGES + CACHE_IMAGES
PRIMARY_HINTS = ("server", "app", "web", "main")
# host paths that are never offered or mounted as app folders
SYSTEM_PATHS = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/var/run",
    "/var/lib",
    "/etc",
    "/boot",
    "/root",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
)
VOLUMES_CACHE_SECONDS = 60
OWN_CONTAINER = re.compile(r"/containers/([0-9a-f]{64})/hostname ")
COMPOSE_FILES = (
    "compose.yaml",
    "compose.yml",
    "docker-compose.yaml",
    "docker-compose.yml",
)


class AppError(Exception):
    """An app operation failed."""


class JobError(AppError):
    """A job that failed; `result` says how (its exit code, its last log lines)."""

    def __init__(self, message: str, result: dict):
        super().__init__(message)
        self.result = result


# the helper label of a host check container
PROBE_HELPER = "probe"
# the schedule of a job (AppSettings.schedules)
SCHEDULE_WANTED = "wanted"
SCHEDULE_MADE = "made"
SCHEDULE_OFF = "off"


def choose_service(override: dict, name: str, on: bool, profiled: bool) -> None:
    """Keep the user's choice for an optional service in compose.override.yaml, as
    compose profiles so `docker compose` on the host runs the same services. A
    service that is off by its own profile stays optional."""
    services = override["services"] = override.get("services") or {}
    spec = services[name] = services.get(name) or {}
    # `!reset` also when there is no profile to remove: it records the choice, so
    # an update doesn't turn a service off that the user turned on
    spec["profiles"] = Reset() if on else [OFF_PROFILE]
    if profiled:
        own = spec[DEFINITION_KEY] = spec.get(DEFINITION_KEY) or {}
        own["optional"] = True


def parse_override(text: str | None, path: str) -> dict:
    """compose.override.yaml as a mapping; one the user broke by hand is named, so
    nothing is changed until it is fixed."""
    try:
        override = load_yaml(text or "") or {}
    except yaml.YAMLError as err:
        raise AppError(f"{path} is not valid YAML, fix it first: {err}") from err

    if not isinstance(override, dict) or not isinstance(
        override.get("services") or {}, dict
    ):
        raise AppError(
            f"{path} must be a mapping with a services mapping, fix it first"
        )

    return override


def is_on(spec: dict, own: dict) -> bool:
    """Whether a service runs, with what the override says about it (`own`)."""
    profiles = own.get("profiles", spec.get("profiles"))
    return not (isinstance(profiles, list) and profiles)  # `!reset` is not a list


def fixed_container_names(
    compose: dict, override: dict, choices: dict[str, bool] | None = None
) -> dict[str, str]:
    """Fixed container names of the services that will run, as {name: service}.
    A service is off when the user turned it off (now, or in the override) or by
    its own compose profile."""
    names: dict[str, str] = {}
    overrides = override.get("services") or {}
    for service, spec in (compose.get("services") or {}).items():
        if not isinstance(spec, dict):
            continue

        own = overrides.get(service)
        own = own if isinstance(own, dict) else {}
        on = (choices or {}).get(service)
        if on is None:
            on = is_on(spec, own)

        name = own.get("container_name") or spec.get("container_name")
        if on and isinstance(name, str) and name:
            names[name] = service

    return names


def container_name_conflicts(
    names: dict[str, str], project: str, data: DockerData
) -> list[str]:
    """Containers outside the project that hold one of its fixed names: compose
    can't create the app's container while one of them is there."""
    return [
        f"{name} (image {c.image}" + (f", app {c.app_key})" if c.project else ")")
        for c in data.containers.values()
        if (name := c.name) in names and c.project != project
    ]


def check_choices(
    definition: AppDefinition,
    wanted: dict[str, bool],
    variants: dict[str, str] | None = None,
) -> None:
    """Only optional services can be turned off, and only the variants a service has
    can be chosen."""
    services, groups = definition.services, definition.groups
    for name, on in wanted.items():
        if name in services and (variant := services[name].variant):
            raise AppError(
                f"{name} is the {variant.name} variant of {variant.of}: choose it "
                f"with variants: {{{variant.of}: {variant.name}}}"
            )

        if name not in services:
            raise AppError(f"service {name} not found")

        if not on and not services[name].optional:
            raise AppError(f"{name} is required and can't be turned off")

    for name, variant in (variants or {}).items():
        if name not in groups:
            raise AppError(f"{name} has no variants")

        if variant not in groups[name]:
            raise AppError(
                f"{name} has no variant {variant}; it has {', '.join(groups[name])}"
            )


def chosen_variants(
    definition: AppDefinition,
    on: dict[str, bool],
    variants: dict[str, str],
    facts: set[str] | None,
) -> dict[str, bool]:
    """Which services of the variant groups run: one of each group that is on, the
    one in `variants`, else the one for the host's hardware."""
    return {
        member: on.get(service, True) and name == chosen
        for service, group in definition.groups.items()
        for chosen in [
            variants.get(service) or choose_variant(definition, service, facts)
        ]
        for name, member in group.items()
    }


def kept_variants(
    definition: AppDefinition, compose: dict, override: dict, installed: set[str]
) -> dict[str, bool]:
    """The same after an update, for the groups the app had: the variant that ran
    goes on running. When two ran (two services before they were variants), the
    default one stops."""
    specs, own = compose.get("services") or {}, override.get("services") or {}
    plan = {}
    for service, group in definition.groups.items():
        if service not in installed:
            continue

        on = [
            member
            for member in group.values()
            if member in installed and is_on(specs[member], own.get(member) or {})
        ]
        plan |= {member: member in on[-1:] for member in group.values()}

    return plan


HOST_GATEWAY = "host.docker.internal"
LOOPBACK = ("localhost", "127.0.0.1", "::1")


def mqtt_values(hass: HomeAssistant, mqtt: dict[str, str] | None) -> dict[str, str]:
    """The broker of Home Assistant's MQTT integration, under the variable names
    the app wants; empty without MQTT. A broker on localhost is Home Assistant's
    host: for a container that is host.docker.internal (extra_hosts is added)."""
    if not mqtt:
        return {}

    entry = next(iter(hass.config_entries.async_entries("mqtt")), None)
    broker = (entry.data if entry else {}) or {}
    if not broker.get("broker"):
        return {}

    host = str(broker["broker"])
    return {
        mqtt["host"]: HOST_GATEWAY if host in LOOPBACK else host,
        mqtt["port"]: str(broker.get("port") or 1883),
        mqtt["username"]: str(broker.get("username") or ""),
        mqtt["password"]: str(broker.get("password") or ""),
    }


def requirement_met(inspect: dict, healthy: bool) -> bool:
    """A container of a required app is up, or a one-off that finished well (an
    init or migration container: no restart policy, or on-failure)."""
    state = inspect.get("State") or {}
    if not state.get("Running"):
        policy = ((inspect.get("HostConfig") or {}).get("RestartPolicy") or {}).get(
            "Name"
        )
        return (
            state.get("Status") == "exited"
            and state.get("ExitCode") == 0
            and policy in (None, "", "no", "on-failure")
        )

    health = (state.get("Health") or {}).get("Status")
    return not healthy or health in (None, "healthy")


def app_ready(inspects: list[dict], healthy: bool) -> bool:
    """Running, apart from one-off containers that finished well; a stopped app is
    not ready even when its containers stopped with code 0."""
    return any((i.get("State") or {}).get("Running") for i in inspects) and all(
        requirement_met(i, healthy) for i in inspects
    )


def local_probe(device: str | None = None, root: str = "/") -> str:
    """PROBE_SCRIPT's lines, read on this machine (Home Assistant is the host)."""
    lines = []
    try:
        with open(os.path.join(root, "proc/device-tree/compatible"), "rb") as file:
            text = file.read().replace(b"\0", b" ").decode("ascii", "replace")
        lines.append(f"compatible={text.strip()}")
    except OSError:
        pass

    drm = os.path.join(root, "sys/class/drm")
    for card in sorted(os.listdir(drm)) if os.path.isdir(drm) else []:
        try:
            with open(os.path.join(drm, card, "device/vendor"), encoding="ascii") as f:
                lines.append(f"vendor={f.read().strip()}")
        except OSError:
            continue

    dev = os.path.join(root, "dev")
    for folder in (dev, os.path.join(dev, "dri")):
        if os.path.isdir(folder):
            lines += [f"dev={name}" for name in sorted(os.listdir(folder))]

    if device and os.path.exists(os.path.join(root, device.lstrip("/"))):
        lines.append("device=yes")

    return "\n".join(lines)


def steady(containers: list, jobs) -> list:
    """The containers of an app that are not jobs: the ones that run all the time."""
    return [c for c in containers if c.service not in jobs]


def set_env_values(text: str | None, values: dict[str, str]) -> str:
    """A .env with these values: lines of the same name changed where they are,
    the others added at the end; comments and other lines stay."""
    lines = (text or "").splitlines()
    left = dict(values)
    for index, line in enumerate(lines):
        name = line.strip().removeprefix("export ").split("=", 1)[0].strip()
        if "=" in line and name in left:
            lines[index] = format_env({name: left.pop(name)}).splitlines()[1]

    lines += format_env(left).splitlines()[1:] if left else []
    return "\n".join(lines) + "\n"


# a dependent app that started this long before what it requires was ready is
# not restarted: it ran fine without it (the required app was only restarted)
EARLY_START_WINDOW = 600


def started_early(dependent: list, required: list, healthy: bool) -> datetime | None:
    """When a required app became ready, if its dependent app started before
    that (both at a boot: the dependent may have missed it); else None."""
    running = [c for c in dependent if c.running and c.started_at]
    ready = [c for c in required if c.running and c.started_at]
    if not running or not ready or len(ready) < len(required):
        return None

    if healthy and any(c.health not in (None, "healthy") for c in ready):
        return None

    started = min(c.started_at for c in running)
    ready_at = max(c.started_at for c in ready)
    if started < ready_at and (ready_at - started).total_seconds() < (
        EARLY_START_WINDOW
    ):
        return ready_at

    return None


def service_list(
    model: ComposeModel,
    language: str | None = None,
    facts: set[str] | None = None,
) -> list[dict]:
    """Each service: what the app says about it, whether it can be turned off,
    whether it is on, and which services that are always on need it. The variants of
    a service are listed with it; `facts` is the host's hardware."""
    definition = model.definition
    services, groups = definition.services, definition.groups
    specs = {**model.services, **model.inactive}
    images = {name: spec.get("image") for name, spec in specs.items()}
    result = []
    for name in specs:
        if name not in services or services[name].variant:
            continue

        group = groups.get(name, {})
        members = {name, *group.values()}
        running = {v: s for v, s in group.items() if s in model.services}
        row = {
            "name": name,
            "image": images[next(iter(running.values()), name)],
            "description": services[name].text(language),
            "optional": services[name].optional,
            "job": services[name].job is not None,
            "on": bool(running) if group else name in model.services,
            "needed_by": sorted(
                other
                for other, other_spec in model.services.items()
                if members & required_dependencies(other_spec)
                and not services[other].optional
            ),
        }
        if group:
            row |= variant_info(definition, name, images, facts, language)
            # the one that runs; None while the service is off
            row["variant"] = next(iter(running), None)

        result.append(row)

    return result


def default_choices(definition: AppDefinition) -> dict[str, bool]:
    """Optional services and whether each is on after an install."""
    return {
        name: service.enabled
        for name, service in definition.services.items()
        if service.optional
    }


class ExistingDataError(AppError):
    """The data folder of a new install already has files: used only when the user
    says so (data moved from another server or CasaOS)."""

    def __init__(self, folder: str):
        super().__init__(
            f"The data folder `{folder}` already has files. Choose another name, "
            "or use the existing files."
        )
        self.folder = folder


class UpdateKeptError(AppError):
    """An update whose new version started and then failed. It is not rolled back:
    the new version may have changed its data (a database migration) in a way the
    old one can't read. The backup stays, so the user can roll back."""


class HostAccessError(AppError):
    """A store app asks for access to the host the user hasn't allowed."""

    def __init__(self, name: str, access: list[str], update: bool = False):
        self.access = access
        what = "needs new access" if update else "asks for access"
        then = "Allow it in Docker Apps to update" if update else "Allow it to install"
        super().__init__(f"{name} {what} to the host: {'; '.join(access)}. {then}.")


def notify_update_kept(hass: HomeAssistant, app_key: str, err: Exception) -> None:
    """Also outside the panel: an update can run from an automation."""
    persistent_notification.async_create(
        hass, str(err), title="Docker Apps", notification_id=f"{DOMAIN}_{app_key}"
    )


def update_kept(name: str, err: Exception) -> UpdateKeptError:
    return UpdateKeptError(
        f"{name} was updated, but {err}. It was not rolled back, as the new version "
        "may already have changed its data. Check its logs; Roll back brings the "
        "earlier version back."
    )


def self_update_message(result: dict) -> str:
    """The notification for a Home Assistant update that didn't work."""
    error = result.get("error") or "unknown error"
    version = (result.get("backup") or {}).get("version") or "the earlier version"
    files = (
        f" Its compose files were put back to {version}."
        if result.get("files_restored")
        else " Its compose files still have the change: fix them before Home "
        "Assistant is recreated."
    )
    if result.get("status") == "rolled_back":
        return (
            f"The new Home Assistant container did not come up: {error}. The "
            f"previous container was started again.{files}"
        )

    if result.get("status") == "failed":
        return f"Home Assistant was not updated: {error}. It kept running.{files}"

    return f"The Home Assistant update failed: {error}.{files}"


def compose_projects(folder: str) -> set[str]:
    """Project names of the compose folders in a folder, with or without containers:
    the folder name the way compose makes a project name of it."""
    try:
        names = os.listdir(folder)
    except OSError:
        return set()

    return {
        re.sub(r"[^a-z0-9_-]", "", name.lower())
        for name in names
        if any(os.path.isfile(os.path.join(folder, name, f)) for f in COMPOSE_FILES)
    }


def is_same_app(stored: dict, store_app: StoreApp) -> bool:
    """Whether a stored app (settings or folder manifest) is this store app, from any
    repository. An app id from before accents became plain letters (ba-kal, now
    baikal) is known by its repository and name."""
    return stored.get("app_id") == store_app.app_id or (
        stored.get("repo_id") == store_app.repo_id
        and stored.get("name") == store_app.name
    )


@dataclass
class ServiceUpdate:
    service: str
    image: str
    current: str
    latest: str
    kind: str  # "tag" or "digest"
    tracked: bool = True
    required: bool = False  # needed by the new app version (upstream compose)
    # a store app: the store's version, when the user's override pins another image
    held: str | None = None

    @property
    def has_update(self) -> bool:
        return self.latest != self.current


@dataclass
class AppUpdate:
    app_key: str
    installed_version: str | None
    latest_version: str | None
    services: list[ServiceUpdate] = field(default_factory=list)
    store_app: StoreApp | None = None
    error: str | None = None
    blocked: str | None = None  # why the update can't be installed automatically
    # host access the new package asks for that the user hasn't allowed yet
    new_access: list[str] = field(default_factory=list)
    # a store app: {service: newer tag in the registry}, not in the store yet; shown
    # only, as the store updates the app
    upstream: dict[str, str] = field(default_factory=dict)
    # what's new in a store update: the store's notes, else those at its release_url
    release_notes: str | None = None

    @property
    def targets(self) -> list[ServiceUpdate]:
        """Services the package update changes."""
        return [s for s in self.services if s.has_update and (s.tracked or s.required)]

    @property
    def kept(self) -> list[ServiceUpdate]:
        """Untracked services that the update leaves as they are."""
        return [s for s in self.services if not s.tracked and not s.required]

    @property
    def has_update(self) -> bool:
        if self.store_app is not None:
            return self.latest_version != self.installed_version

        return any(s.tracked for s in self.targets)

    def summary(self) -> str:
        if self.store_app is not None:
            return f"{self.store_app.name} {self.installed_version} → {self.latest_version}"

        text = ", ".join(
            f"{s.service}: {s.current} → {s.latest}"
            + (" (required)" if s.required else "")
            for s in self.targets
        )
        return f"{text}. On hold: {self.blocked}" if self.blocked else text


@dataclass
class AppSettings:
    managed: bool = False
    # tracked services; None means every service except untracked images
    services: list[str] | None = None
    include: str | None = None
    exclude: str | None = None
    upstream: str | None = None  # upstream compose URL with {version}
    allow_db_minor: bool = False
    # app launcher card; None means on for store apps, off for found projects
    launcher: bool | None = None
    store: dict | None = None
    history: list[dict] = field(default_factory=list)
    # untracked service -> version whose update was skipped
    skipped: dict[str, str] = field(default_factory=dict)
    # job service -> its schedule (an automation): wanted (to make), made, or off
    # (declined, or deleted by the user: never made again by itself)
    schedules: dict[str, str] = field(default_factory=dict)
    # requirements (Requirement.key) missing when the user installed the app
    # anyway: it starts without them while they are missing
    ignored_requirements: list[str] = field(default_factory=list)

    @property
    def store_app_id(self) -> str | None:
        """Id of the store app this app was installed from."""
        return f"{self.store['repo_id']}.{self.store['app_id']}" if self.store else None


def image_name(image: str) -> str:
    return split_image(image)[0].rsplit("/", 1)[-1].lower()


def _normal_image(image: str) -> str:
    """An image as Docker Hub names it in full: valkey/valkey and
    docker.io/valkey/valkey are the same, postgres is library/postgres."""
    name, tag, digest = split_image(image.strip())
    name = name.lower().removeprefix("docker.io/").removeprefix("index.docker.io/")
    if "/" not in name:
        name = f"library/{name}"

    return f"{name}:{tag or 'latest'}" + (f"@{digest}" if digest else "")


def _same_image(a: str, b: str) -> bool:
    return _normal_image(a) == _normal_image(b)


def _image_label(image: str) -> str:
    """The tag of an image, else its short digest."""
    _, tag, digest = split_image(image)
    return tag or (short_digest(digest) if digest else "latest")


def is_database_image(image: str) -> bool:
    return any(hint in image_name(image) for hint in DATABASE_IMAGES)


def major(tag: str | None) -> int | None:
    parsed = parse_tag(tag or "")
    return parsed[1][0] if parsed else None


def own_container_id(mountinfo: str = "/proc/self/mountinfo") -> str | None:
    """Return the id of the container Home Assistant runs in, if any.

    Docker bind-mounts `<data-root>/containers/<id>/hostname` into every container.
    The data root is not always /var/lib/docker, so only the tail is matched.
    """
    try:
        with open(mountinfo, encoding="utf-8") as file:
            match = OWN_CONTAINER.search(file.read())
    except OSError:
        return None

    return match[1] if match else None


def system_path(path: str | None) -> bool:
    """Host paths that are not app data: /proc, /dev, the Docker socket, ...

    Compared as Docker sees them (`/srv/../etc` is /etc) and by whole folder
    names (`/devices` is not /dev).
    """
    if not path:
        return True

    path = posixpath.normpath("/" + path.lstrip("/"))
    return (
        path == "/"
        or path.endswith(".sock")
        or any(path == p or path.startswith(p + "/") for p in SYSTEM_PATHS)
    )


def mount_entry(volume, model: ComposeModel) -> dict | None:
    """{type, source, target, read_only} of a compose volume; None for tmpfs."""
    if isinstance(volume, dict):
        kind = volume.get("type", "volume")
        if kind == "tmpfs":
            return None

        source, target = volume.get("source"), volume.get("target")
        read_only = bool(volume.get("read_only"))
    else:
        source, target, mode = split_volume(volume)
        read_only = "ro" in mode.split(",")
        if source is None:  # anonymous volume
            return {
                "type": "volume",
                "source": None,
                "target": target,
                "read_only": False,
            }

        kind = "bind" if is_bind_source(source) else "volume"

    if kind == "bind" and source:
        source = model.resolve(source)

    return {"type": kind, "source": source, "target": target, "read_only": read_only}


def mount_text(mount: dict) -> str:
    """A mount as a short compose volume: `source:target[:ro]`."""
    if not mount["source"]:
        return mount["target"]

    suffix = ":ro" if mount["read_only"] else ""
    return f"{mount['source']}:{mount['target']}{suffix}"


def check_mount(mount: dict) -> None:
    """Refuse mounts that can't work or would hand over the host."""
    target, source = mount["target"], mount["source"]
    if not target.startswith("/") or target == "/":
        raise AppError(f"the path in the app must be absolute, not '{target}'")

    if source is None:
        return

    if source.startswith("/"):
        if system_path(source):
            raise AppError(f"{source} can't be mounted into an app")
    elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", source):
        raise AppError(f"'{source}' is not a folder path or a Docker volume name")


def published_host_ports(data: DockerData) -> set[int]:
    """Host ports that containers publish."""
    return {
        int(port.split(":", 1)[0])
        for container in data.containers.values()
        for port in container.ports
    }


def first_free_port(candidates: list[int]) -> int | None:
    """The first candidate nothing on this host listens on."""
    return next((port for port in candidates if not host_ports_in_use({port})), None)


def host_ports_in_use(ports: set[int]) -> set[int]:
    """Ports that something on this host already listens on (TCP).

    Only meaningful when Home Assistant runs with the host network: it then sees
    the ports of host processes and of host-network containers too.
    """
    busy = set()
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("0.0.0.0", port))
            except OSError:
                busy.add(port)

    return busy


def primary_service(
    app_key: str, services: list[ServiceUpdate]
) -> ServiceUpdate | None:
    """The service whose version names the app: same name, then a hint, then first."""
    tagged = [s for s in services if s.kind == "tag"] or services
    for service in tagged:
        if service.service == app_key:
            return service

    for hint in PRIMARY_HINTS:
        for service in tagged:
            if hint in service.service:
                return service

    return tagged[0] if tagged else None


class AppManager:
    """Owns managed-app state and runs app operations."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        client: DockerClient,
        registry: RegistryClient,
        apps_root: str,
        data_root: str,
        untracked: list[str] | None = None,
        http=None,
        owner: tuple[int, int] | None = None,
    ):
        self.hass = hass
        # the user and group app files belong to (PUID/PGID of the apps too), so
        # tools running as that user (a file browser, an editor) can open them
        self.owner = owner
        self.client = client
        self.registry = registry
        self.http = http
        if untracked is None:
            untracked = DEFAULT_UNTRACKED

        self.untracked = [u.lower() for u in untracked]
        self.engine = ComposeEngine(client)
        self.apps_root = apps_root.rstrip("/")
        self.data_root = data_root.rstrip("/")
        self.settings: dict[str, AppSettings] = {}
        self.busy: dict[str, str] = {}
        # app key -> what it waits for before it starts (a required app, a port)
        self.waiting: dict[str, str] = {}
        # app key -> store app id, while a store app is being installed
        self.installing: dict[str, str] = {}
        self.progress: dict[str, float | None] = {}
        self.self_container_id: str | None = None
        self.self_inspect: dict | None = None
        self.paths = PathMap(None)
        # private: it holds the generated passwords of all store apps
        self._store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.apps", private=True
        )
        self._listeners: list[Callable[[], None]] = []
        # app key -> x-docker-apps definition of its compose files, and the
        # modification times they were read at
        self.definitions: dict[str, AppDefinition] = {}
        self._definition_times: dict[str, tuple] = {}
        self._definitions_lock = asyncio.Lock()
        self._definitions_again: DockerData | None = None
        self._locks: dict[str, asyncio.Lock] = {}
        self._volumes_cache: tuple[list[dict], float] | None = None
        # (app, service) of the jobs running now
        self.running_jobs: set[tuple[str, str]] = set()
        # (dependent app, ready time of what it requires): restarted once
        self._restarted: set[tuple[str, datetime]] = set()
        # what the host has, for image variants (read once)
        self._hardware: set[str] | None = None
        # runs a background task of the config entry (a reload stops it)
        self.start_task: Callable[[Coroutine, str], None] = lambda job, name: (
            hass.async_create_background_task(job, name)
        )

    # --- state ---

    async def async_setup(self) -> None:
        data = await self._store.async_load() or {}
        self.settings = {
            key: AppSettings(**value) for key, value in (data.get("apps") or {}).items()
        }
        self.self_container_id = await self.hass.async_add_executor_job(
            own_container_id
        )
        if self.self_container_id:
            try:
                self.self_inspect = await self.client.async_container_inspect(
                    self.self_container_id
                )
            except DockerError as err:
                _LOGGER.warning("Can't inspect the Home Assistant container: %s", err)

        self.paths = PathMap.from_inspect(self.self_inspect)

    async def async_check_self_update(self) -> bool:
        """Show the outcome of a Home Assistant update that the helper left (when
        it didn't work); True when there was one."""
        path = self.hass.config.path(RESULT_FILE)

        def take() -> str | None:
            text = read_text(path)
            if text is not None:
                remove_file(path)

            return text

        try:
            text = await self.hass.async_add_executor_job(take)
            result = json.loads(text) if text else None
        except (OSError, ValueError) as err:
            _LOGGER.warning(
                "Can't read the result of the Home Assistant update: %s", err
            )
            return False

        if not isinstance(result, dict):
            return False

        if result.get("status") == "updated":
            _LOGGER.info("Home Assistant was updated")
            return True

        app_key = str(result.get("app"))
        backup = result.get("backup") or {}
        settings = self.settings.get(app_key)
        if settings and result.get("files_restored"):
            # the files are that backup again: it's the installed version now
            entry = next(
                (h for h in settings.history if h.get("dir") == backup.get("dir")), None
            )
            if entry is not None:
                if entry.get("store"):
                    settings.store = entry["store"]

                settings.history.remove(entry)
                await self.async_save()
                await self._async_remove_backup(entry)

        persistent_notification.async_create(
            self.hass,
            self_update_message(result),
            title="Docker Apps",
            notification_id=f"{DOMAIN}_{app_key}",
        )
        _LOGGER.error("Home Assistant update: %s", result)
        return True

    async def async_check_self_update_at_start(self) -> bool:
        """The outcome of an update of this container. True when the helper is
        still watching the new one (it writes the outcome after that): then
        `async_watch_self_update` waits for it."""
        if await self.async_check_self_update():
            return False

        try:
            containers = await self.client.async_containers()
        except DockerError:
            return False

        return any(
            # the updater; a host check (probe) watches nothing
            (c.get("Labels") or {}).get(LABEL_HELPER) not in (None, "", PROBE_HELPER)
            and c.get("State") == "running"
            for c in containers
        )

    async def async_watch_self_update(self) -> None:
        """Wait for the helper's outcome. A new container that comes up restarts
        Home Assistant, which reads it at setup; one that doesn't come up never
        stops this one. Runs as a task of the config entry: a reload stops it, and
        the new setup watches again."""
        for _ in range(SELF_UPDATE_WATCH // 10):
            await asyncio.sleep(10)
            if await self.async_check_self_update():
                return

    async def async_save(self) -> None:
        await self._store.async_save(
            {"apps": {key: asdict(value) for key, value in self.settings.items()}}
        )

    async def async_refresh_definitions(self, data: DockerData) -> bool:
        """Read the definitions of apps whose compose files changed; True when any
        definition changed. Files are only read again when they were modified. A
        refresh asked for while one runs makes that one read once more when it is
        done: Docker sends events in bursts."""
        if self._definitions_lock.locked():
            self._definitions_again = data
            return False

        changed = False
        async with self._definitions_lock:
            while data is not None:
                self._definitions_again = None
                changed |= await self._async_read_definitions(data)
                data = self._definitions_again

        return changed

    async def _async_read_definitions(self, data: DockerData) -> bool:
        apps = {k: a for k, a in data.apps.items() if a.config_files}

        def times() -> dict[str, tuple]:
            result = {}
            for key, app in apps.items():
                stamps = []
                for file in [*app.config_files, f"{app.working_dir}/.env"]:
                    try:
                        stat = os.stat(self.local_path(file))
                        # the size too: two saves within one clock tick (about
                        # 15 ms on Windows) can share a modification time
                        stamps.append((stat.st_mtime_ns, stat.st_size))
                    except (AppError, OSError):
                        stamps.append(None)

                result[key] = tuple(stamps)

            return result

        current = await self.hass.async_add_executor_job(times)
        changed = set(self.definitions) - set(apps)
        for key in changed:
            self.definitions.pop(key, None)
            self._definition_times.pop(key, None)

        for key, stamp in current.items():
            if self._definition_times.get(key) == stamp:
                continue

            try:
                definition = (await self.async_load_model(apps[key])).definition
            except Exception as err:  # noqa: BLE001
                # any app's files, also ones the user wrote by hand (a .env that
                # is not UTF-8): the last good definition stays, its entities
                # too, and the files are read again next time
                _LOGGER.debug("%s: compose files not readable: %s", key, err)
                continue

            self._definition_times[key] = stamp
            if definition != self.definitions.get(key):
                self.definitions[key] = definition
                changed.add(key)
                for problem in definition.problems:
                    _LOGGER.warning("%s: x-docker-apps %s", key, problem)

        return bool(changed)

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def get(self, app_key: str) -> AppSettings:
        return self.settings.get(app_key) or AppSettings()

    def is_managed(self, app_key: str) -> bool:
        return self.get(app_key).managed

    def in_launcher(self, app_key: str, has_web: bool = True) -> bool:
        """Shown in the app launcher: the user's choice, else store apps with a web
        UI (a service such as a broker has nothing to open)."""
        settings = self.get(app_key)
        if settings.launcher is not None:
            return settings.launcher

        return bool(settings.store) and has_web

    async def async_configure(self, app_key: str, **changes) -> None:
        """Change AppSettings fields; empty strings and lists clear a field."""
        settings = self.settings.setdefault(app_key, AppSettings())
        for name, value in changes.items():
            setattr(settings, name, value if isinstance(value, bool) else value or None)

        if settings == AppSettings():
            self.settings.pop(app_key)

        await self.async_save()
        self._notify()

    async def async_skip(self, app_key: str, versions: dict[str, str]) -> None:
        """Hide these versions of untracked services until a newer one comes."""
        self.settings.setdefault(app_key, AppSettings()).skipped.update(versions)
        await self.async_save()
        self._notify()

    def service_images(
        self, app_key: str, data: DockerData
    ) -> dict[str, tuple[str, bool]]:
        """Return {service: (running image, tracked)} of an app."""
        images = {c.service or c.name: c.image for c in data.app_containers(app_key)}
        tracked = self.get(app_key).services
        if tracked is not None:
            return {s: (i, s in tracked) for s, i in images.items()}

        return {
            s: (i, not any(hint in image_name(i) for hint in self.untracked))
            for s, i in images.items()
        }

    async def _async_store_services(
        self, app_key: str, data: DockerData, store_app: StoreApp, changes: bool = True
    ) -> list[ServiceUpdate] | None:
        """The services whose image the new store package changes, as the app
        would run it: rendered with the app's values, under its override. Services
        the override pins to another image than the package's are listed too, with
        the package's version in `held`. Without `changes` (no new package), only
        those. None when the package can't be read.

        Every service counts as tracked: a package replaces the whole compose file,
        so it moves untracked services (databases) too."""
        store = dict(self.get(app_key).store or {})
        app = data.apps.get(app_key)
        override_path = self.override_path(app) if app else None

        def images(
            override: str | None,
        ) -> tuple[dict[str, str], set[str], dict[str, str]]:
            compose, env = self._render(
                store_app,
                app_key,
                dict(store.get("values") or {}),
                store.get("renamed_containers", False),
                store.get("own_data_folder", False),
            )
            services = parse_services(interpolate(compose, env))
            pinned = parse_services(override) if override else {}
            definition = parse_definition(safe_load(compose))
            optional = {name for name, s in definition.services.items() if s.optional}
            # one of them runs in place of the others: the others are not new
            optional |= stopped_variants(definition, set())
            wanted, held = {}, {}
            for name, service in services.items():
                own = (pinned.get(name) or {}).get("image")
                image = own or service.get("image")
                if isinstance(image, str):
                    wanted[name] = image

                package = service.get("image")
                if own and isinstance(package, str) and not _same_image(own, package):
                    held[name] = _image_label(package)

            return wanted, optional, held

        try:
            override = await self._read(override_path) if override_path else None
            if not changes and not (override and "image" in override):
                return []  # no new package, and nothing the user pins: no work

            wanted, optional, held = await self.hass.async_add_executor_job(
                images, override
            )
        except Exception as err:  # noqa: BLE001
            # a package that can't be read only loses its list of changes
            _LOGGER.debug("Changes of the %s package: %s", app_key, err)
            return None

        running = {s: i for s, (i, _) in self.service_images(app_key, data).items()}
        result = []
        for service, new in wanted.items():
            image = running.get(service)
            if image is None:
                if changes and service not in optional:  # a new service of the package
                    result.append(
                        ServiceUpdate(service, new, "-", _image_label(new), "image")
                    )

                continue

            if _same_image(image, new) or not changes:
                if service in held:  # the user's image stays
                    label = _image_label(image)
                    result.append(
                        ServiceUpdate(
                            service, image, label, label, "tag", held=held[service]
                        )
                    )

                continue

            name, tag, digest = split_image(image)
            new_name, new_tag, new_digest = split_image(new)
            if not _same_image(name, new_name):
                current, latest, kind = image, new, "image"
            elif (tag or "latest") != (new_tag or "latest"):
                current, latest, kind = tag or "latest", new_tag or "latest", "tag"
            else:
                current = short_digest(digest) if digest else "-"
                latest = short_digest(new_digest) if new_digest else "-"
                kind = "digest"

            result.append(
                ServiceUpdate(
                    service, image, current, latest, kind, held=held.get(service)
                )
            )

        return result

    async def _async_store_upstream(
        self, app_key: str, data: DockerData, update: AppUpdate
    ) -> dict[str, str]:
        """Newer tags in the registry than the store package brings, for the
        tracked services: shown only, as the store decides when the app moves."""
        settings = self.get(app_key)
        coming = {s.service: s.latest for s in update.services if s.kind == "tag"}
        # the user's own image, not the store's: its tags say nothing about the store
        held = {s.service for s in update.services if s.held}
        found = {}
        for service, (image, tracked) in self.service_images(app_key, data).items():
            tag = split_image(image)[1] or "latest"
            if not tracked or is_floating(tag) or service in held:
                continue

            try:
                tags = await self.registry.async_tags(image)
            except (
                RegistryError,
                DockerError,
                ValueError,
                OSError,
                ClientError,
            ) as err:
                _LOGGER.debug("Upstream of %s/%s: %s", app_key, service, err)
                continue

            base = coming.get(service, tag)
            try:
                newest = newest_tag(base, tags, settings.include, settings.exclude)
            except re.error:  # a filter that isn't a regular expression
                newest = newest_tag(base, tags)

            if newest:
                found[service] = newest

        return found

    def own_info(self, app_key: str, language: str | None = None) -> dict:
        """What an app you wrote says about itself in x-docker-apps: title,
        tagline, description, icon, category, website. A store app's info is the
        store's."""
        info = self.definitions.get(app_key, AppDefinition()).info

        def text(name: str) -> str:
            value = info.get(name)
            return (
                pick_translation(translations(value), language) or english(value)
                if value is not None
                else ""
            )

        category = info.get("category")
        return {
            name: value
            for name, value in {
                "title": text("title"),
                "tagline": text("tagline"),
                "description": text("description"),
                "icon": text("icon"),
                "website": text("website"),
                "categories": [str(c) for c in category]
                if isinstance(category, list)
                else [text("category")]
                if category
                else [],
            }.items()
            if value
        }

    def display_name(self, app: AppInfo) -> str:
        return (
            (self.get(app.key).store or {}).get("name")
            or self.own_info(app.key).get("title")
            or app.name
        )

    def display_icon(self, app_key: str) -> str | None:
        """The store's icon, else the one the app's x-docker-apps names."""
        return (self.get(app_key).store or {}).get("icon") or self.own_info(
            app_key
        ).get("icon")

    def display_version(self, app: AppInfo, data: DockerData) -> str | None:
        """The store version, else the image version of the main container."""
        store = self.get(app.key).store or {}
        if store.get("version"):
            return store["version"]

        containers = data.app_containers(app.key)
        main = next(
            (c for c in containers if c.service == store.get("main_service")),
            containers[0] if containers else None,
        )
        return main.image_version if main else None

    def history_versions(self, app_key: str) -> list[str]:
        return [h["version"] for h in self.get(app_key).history if h.get("version")]

    @property
    def host_network(self) -> bool:
        """True when Home Assistant runs with the host network."""
        host = (self.self_inspect or {}).get("HostConfig") or {}
        return host.get("NetworkMode") == "host"

    @property
    def self_app(self) -> str | None:
        """Key of the app Home Assistant runs in (compose project or container name)."""
        if self.self_inspect is None:
            return None

        labels = (self.self_inspect.get("Config") or {}).get("Labels") or {}
        return labels.get(LABEL_PROJECT) or self.self_inspect.get("Name", "").lstrip(
            "/"
        )

    def self_service(self, data: DockerData | None, app_key: str) -> str | None:
        """Return the service of the Home Assistant container if it is in this app."""
        if data is None:
            return None

        return next(
            (
                c.service
                for c in data.app_containers(app_key)
                if c.id == self.self_container_id
            ),
            None,
        )

    # --- files ---

    def local_path(self, host_path: str) -> str:
        local = self.paths.to_local(host_path)
        if local is None:
            raise AppError(
                f"{host_path} is not mounted into the Home Assistant container. "
                "Add it as a volume with the same path to manage this app."
            )

        return local

    def can_edit(self, app: AppInfo) -> bool:
        return (
            bool(app.working_dir) and self.paths.to_local(app.working_dir) is not None
        )

    async def _read(self, host_path: str) -> str | None:
        return await self.hass.async_add_executor_job(
            read_text, self.local_path(host_path)
        )

    async def _write(self, host_path: str, content: str) -> None:
        await self.hass.async_add_executor_job(
            write_text,
            self.local_path(host_path),
            content,
            is_private(host_path),
            self.owner,
        )

    async def async_load_model(
        self, app: AppInfo, overrides: dict[str, str] | None = None
    ) -> ComposeModel:
        """Read and parse the compose project of an app (with optional new contents)."""
        if not app.config_files:
            raise AppError(f"{app.key} is not a compose project")

        overrides = overrides or {}
        env_file = f"{app.working_dir}/.env"

        def load() -> ComposeModel:
            contents = {}
            for file in app.config_files:
                text = (
                    overrides[file]
                    if file in overrides
                    else read_text(self.local_path(file))
                )
                if text is None:
                    raise AppError(f"{file} not found")

                contents[file] = text

            env_text = (
                overrides[env_file]
                if env_file in overrides
                else read_text(self.local_path(env_file))
            )
            return load_model(
                app.project,
                app.working_dir,
                contents,
                env_text,
                env_file if env_text is not None else None,
                read_file=lambda p: read_text(self.local_path(p)),
            )

        return await self.hass.async_add_executor_job(load)

    # --- update checks ---

    async def async_check_updates(
        self, data: DockerData, catalog: dict[str, StoreApp]
    ) -> dict[str, AppUpdate]:
        results = {}
        # a copy: Managed can be switched while the registries are queried
        for app_key, settings in list(self.settings.items()):
            if not settings.managed or app_key not in data.apps:
                continue

            try:
                results[app_key] = await self._async_check_app(app_key, data, catalog)
            except (RegistryError, DockerError, OSError, ValueError, re.error) as err:
                # a bad tag filter of one app doesn't stop the others
                _LOGGER.warning("Update check for %s failed: %s", app_key, err)
                results[app_key] = AppUpdate(app_key, None, None, error=str(err))

        return results

    async def _async_check_app(
        self, app_key: str, data: DockerData, catalog: dict[str, StoreApp]
    ) -> AppUpdate:
        settings = self.get(app_key)
        if store := settings.store:
            store_app = catalog.get(settings.store_app_id) or next(
                (
                    a
                    for a in catalog.values()
                    if a.repo_id == store.get("repo_id") and is_same_app(store, a)
                ),
                None,
            )
            installed = store.get("version") or store.get("package_version")
            latest = installed
            # an app without a version was recorded with its package number as one
            version = store.get("version")
            if version == store.get("package_version") and str(version).isdigit():
                version = None

            if store_app and store_app.is_newer_than(
                store.get("package_version"),
                store.get("content_hash"),
                version,
                store.get("revision", False),
            ):
                latest = store_app.version or store_app.package_version
                # the same app version, also written another way (2.1.4-alpine)
                if latest == installed or compare_releases(latest, installed) == 0:
                    latest = f"{installed} (package {store_app.package_version})"

            update = AppUpdate(app_key, installed, latest, store_app=store_app)
            if store_app:
                services = await self._async_store_services(
                    app_key, data, store_app, changes=latest != installed
                )
                update.services = services or []
                if services is None and latest != installed:
                    update.error = "the changes of the new package can't be listed"

                update.upstream = await self._async_store_upstream(
                    app_key, data, update
                )
                if latest != installed:
                    try:
                        update.release_notes = await release_notes(store_app, self.http)
                    except Exception as err:  # noqa: BLE001
                        # notes are extra: without them the update is the same
                        _LOGGER.debug("Release notes of %s left out: %s", app_key, err)
                        update.release_notes = None

            if store_app and latest != installed:
                try:
                    update.new_access = await self.async_new_access(app_key, store_app)
                except AppError as err:
                    update.blocked = str(err)

                if update.new_access:
                    update.blocked = (
                        f"{latest} needs new access to the host: "
                        f"{'; '.join(update.new_access)}. Allow it to update."
                    )

            return update

        services = []
        errors = []
        for service, (image, tracked) in self.service_images(app_key, data).items():
            try:
                result = await self._async_check_service(service, image, settings)
            except (
                RegistryError,
                DockerError,
                ValueError,
                OSError,
                ClientError,
            ) as err:
                # one image that can't be checked doesn't hide the others
                _LOGGER.debug(
                    "Update check for %s/%s failed: %s", app_key, service, err
                )
                tag = split_image(image)[1] or "latest"
                result = ServiceUpdate(service, image, tag, tag, "tag")
                if tracked:
                    errors.append(f"{service}: {err}")

            result.tracked = tracked
            if not tracked and settings.skipped.get(service) == result.latest:
                result.latest = result.current

            services.append(result)

        primary = primary_service(app_key, [s for s in services if s.tracked])
        update = AppUpdate(
            app_key,
            primary.current if primary else None,
            None,
            services,
            error="; ".join(errors) or None,
        )
        if primary and primary.has_update and settings.upstream:
            await self._async_apply_upstream(update, primary, settings)

        update.latest_version = update.installed_version
        if primary and primary.has_update:
            update.latest_version = primary.latest
        elif count := sum(s.tracked for s in update.targets):
            update.latest_version = (
                f"{update.installed_version} (+{count} image{'s' if count > 1 else ''})"
            )

        return update

    async def _async_apply_upstream(
        self, update: AppUpdate, primary: ServiceUpdate, settings: AppSettings
    ) -> None:
        """Use the upstream compose of the new version to find required services.

        Services whose image changes there are updated with the app. A database
        image that needs a new major version (or a minor one, unless allowed) puts
        the whole update on hold until it's upgraded by hand.
        """
        url = settings.upstream.replace("{version}", primary.latest)
        try:
            async with self.http.get(url) as resp:
                if resp.status >= 400:
                    raise AppError(f"HTTP {resp.status}")

                upstream = parse_services(await resp.text())
        except Exception as err:  # noqa: BLE001
            update.error = f"upstream compose {url}: {err}"
            return

        by_image = {
            image_name(str(spec.get("image", ""))): spec for spec in upstream.values()
        }
        blocked = []
        for service in update.services:
            if service is primary:
                continue

            spec = upstream.get(service.service) or by_image.get(
                image_name(service.image)
            )
            raw = str((spec or {}).get("image") or "")
            wanted = split_image(raw)[1] if raw and "$" not in raw else None
            if not wanted or wanted == service.current:
                continue

            if is_database_image(service.image) and not (
                settings.allow_db_minor and major(wanted) == major(service.current)
            ):
                blocked.append(
                    f"{service.service} needs {image_name(service.image)}:{wanted} "
                    f"(installed {service.current})"
                )
                continue

            service.latest = wanted
            service.required = True

        if blocked:
            update.blocked = (
                f"{primary.latest} requires a database upgrade: {'; '.join(blocked)}. "
                "Upgrade the database by hand first."
            )

    async def _async_check_service(
        self, service: str, image: str, settings: AppSettings
    ) -> ServiceUpdate:
        repository, tag, _ = split_image(image)
        tag = tag or "latest"
        if not is_floating(tag):
            tags = await self.registry.async_tags(image)
            latest = newest_tag(tag, tags, settings.include, settings.exclude)
            return ServiceUpdate(service, image, tag, latest or tag, "tag")

        local = await self.client.async_image_inspect(image)
        local_digests = [
            d.split("@", 1)[1]
            for d in (local or {}).get("RepoDigests") or []
            if "@" in d
        ]
        remote = await self.registry.async_digest(f"{repository}:{tag}")
        current = short_digest(local_digests[0]) if local_digests else tag
        if not remote or not local_digests or remote in local_digests:
            return ServiceUpdate(service, image, current, current, "digest")

        return ServiceUpdate(service, image, current, short_digest(remote), "digest")

    # --- operations ---

    @asynccontextmanager
    async def _operation(self, app_key: str, action: str):
        """One operation per app at a time, shown as busy, with Docker errors as AppError."""
        lock = self._locks.setdefault(app_key, asyncio.Lock())
        async with lock:
            self.check_alone(app_key)
            self.busy[app_key] = action
            self.progress[app_key] = 0
            self._notify()
            try:
                yield
            except (ComposeError, DockerError) as err:
                raise AppError(str(err)) from err
            finally:
                self.busy.pop(app_key, None)
                self.progress.pop(app_key, None)
                self._notify()

    def check_alone(self, app_key: str) -> None:
        """Home Assistant's own app changes alone: its update restarts Home
        Assistant, which would cut off the operations of other apps."""
        own = self.self_app
        if own is None:
            return

        if app_key == own and (others := sorted(set(self.busy) - {own})):
            raise AppError(
                f"{', '.join(others)} still changing; "
                "change Home Assistant when they are done"
            )

        if app_key != own and own in self.busy:
            raise AppError("Home Assistant is updating; try again after it restarts")

    def _progress(self, app_key: str, start: float, end: float):
        def report(message: str, fraction: float | None):
            _LOGGER.debug("%s: %s", app_key, message)
            if fraction is not None:
                self.progress[app_key] = round(start + (end - start) * fraction, 1)
                self._notify()

        return report

    async def _async_apply(
        self,
        app_key: str,
        model: ComposeModel,
        data: DockerData,
        pull: bool,
        force: bool = False,
        started: list[str] | None = None,
        backup: dict | None = None,
        only: list[str] | None = None,
        ignore: list[str] | None = None,
    ) -> None:
        """Pull (optional) and bring the project up; self-updates are handed off,
        with the backup to put back when the new Home Assistant doesn't come up.
        With `only`, the other services are left as they are (an update).
        `ignore`: see _async_requirements."""
        if pull:
            await self.engine.async_pull(
                model, services=only, progress=self._progress(app_key, 0, 60)
            )

        await self._async_requirements(app_key, model.definition, data, ignore=ignore)
        ha_service = self.self_service(data, app_key)
        skip = {ha_service} if ha_service else set()
        if only is not None:
            # also when their containers came from docker compose, whose config
            # hash differs from ours: recreating a database here would stop the
            # update from being rolled back
            skip |= set(model.services) - set(only)

        await self.engine.async_up(
            model,
            force_recreate=force,
            progress=self._progress(app_key, 60 if pull else 0, 100),
            skip=skip or None,
            started=started,
            # jobs run on their schedule: made ready, not started
            create_only=set(model.definition.jobs) or None,
        )
        if ha_service and await async_start_self_update(
            self, app_key, model, ha_service, backup
        ):
            self.start_task(self.async_watch_self_update(), f"{DOMAIN} self-update")

    async def async_app_action(
        self, app_key: str, data: DockerData, action: str
    ) -> None:
        """Start, stop or restart all containers of an app. A start or restart
        first starts what the app requires, then its services in dependency order."""
        containers = data.app_containers(app_key)
        if not containers:
            raise AppError(f"app {app_key} not found")

        if action == "stop" and self.self_service(data, app_key):
            raise AppError("Home Assistant can't stop its own app")

        self.check_alone(app_key)
        if action in ("start", "restart"):
            try:
                await self._async_start_app(app_key, data, action=action)
            except ComposeError as err:  # a dependency that is unhealthy or late
                raise AppError(str(err)) from err

            return

        await asyncio.gather(
            *(self.client.async_container_action(c.id, action) for c in containers)
        )

    # --- dependencies ---

    def find_app(self, name: str, data: DockerData) -> str | None:
        """An installed app by its name, or by the store app it was installed from."""
        if name in data.apps:
            return name

        return next(
            (
                key
                for key, s in self.settings.items()
                if key in data.apps and (s.store or {}).get("app_id") == name
            ),
            None,
        )

    def _required_apps(self, definition: AppDefinition, data: DockerData) -> list[str]:
        return [
            target
            for r in definition.requires
            if r.app and (target := self.find_app(r.app, data))
        ]

    def required_by(self, data: DockerData) -> dict[str, list[str]]:
        """Installed app: the apps that require it."""
        result: dict[str, list[str]] = {}
        for key, definition in self.definitions.items():
            for target in self._required_apps(definition, data):
                result.setdefault(target, []).append(key)

        return {k: sorted(v) for k, v in result.items()}

    async def _async_start_app(
        self,
        app_key: str,
        data: DockerData,
        chain: tuple[str, ...] = (),
        action: str = "start",
    ) -> None:
        app = data.apps[app_key]
        containers = data.app_containers(app_key)
        model = None
        if app.config_files:
            try:
                model = await self.async_load_model(app)
            except Exception as err:  # noqa: BLE001
                # an app whose files can't be read still starts, just in no order
                _LOGGER.debug("%s starts unordered: %s", app_key, err)

        if model is not None:
            await self._async_requirements(app_key, model.definition, data, chain)
            # jobs run on their schedule, not with the app
            containers = steady(containers, model.definition.jobs)
        else:
            containers = steady(containers, self.jobs_of(app_key))

        by_service = {c.service: c for c in containers if c.service}
        order = []
        if model is not None and (
            wanted := [s for s in model.services if s in by_service]
        ):
            try:
                # dependencies without a container (removed outside) are left out
                order = [s for s in start_order(model, wanted) if s in by_service]
            except ComposeError:
                order = []

        # Home Assistant's own container last: restarting it ends this code
        own = next((c for c in containers if c.id == self.self_container_id), None)
        started: dict[str, str] = {}
        for service in order:
            if own and by_service[service] is own:
                continue

            for dep, condition in depends_on(model.services[service]).items():
                if dep in started:
                    await self.engine.async_wait_for(started[dep], condition, dep)

            await self.client.async_container_action(by_service[service].id, action)
            started[service] = by_service[service].id

        await asyncio.gather(
            *(
                self.client.async_container_action(c.id, action)
                for c in containers
                if c.service not in started and c is not own
            )
        )
        if own:
            await self.client.async_container_action(own.id, action)

    async def _async_requirements(
        self,
        app_key: str,
        definition: AppDefinition,
        data: DockerData | None,
        chain: tuple[str, ...] = (),
        ignore: list[str] | None = None,
    ) -> None:
        """Start or wait for what an app requires, in the order it lists them.
        What the user ignored on install (`ignore`, else as the settings say) is
        not waited for while it is missing; a port is, when an app was started just
        now: it can be the one of that app."""
        if not definition.requires:
            return

        if ignore is None:
            ignore = self.get(app_key).ignored_requirements

        data = data or await self.client.async_fetch()
        graph = {
            key: self._required_apps(other, data)
            for key, other in self.definitions.items()
        }
        graph[app_key] = self._required_apps(definition, data)
        if app_key in requirement_loops(graph):
            raise AppError(f"{app_key}: apps can't require each other")

        chain = (*chain, app_key)
        started = False
        for requirement in definition.requires:
            ignored = requirement.key in ignore
            if requirement.port:
                if not ignored or started:
                    try:
                        await self._async_wait_port(app_key, requirement)
                    except AppError as err:
                        if not ignored:
                            raise

                        _LOGGER.info("%s; it starts without it", err)

                continue

            if requirement.device:
                if not ignored:
                    await self._async_wait_device(app_key, requirement)

                continue

            target = self.find_app(requirement.app, data)
            if target is None and (ignored or not requirement.required):
                continue  # used when installed

            if target is None:
                raise AppError(
                    f"{app_key} requires {requirement.app}, which is not installed"
                )

            if target in chain:
                raise AppError(
                    f"{' → '.join((*chain, target))}: apps can't require each other"
                )

            # also a partly running app is started: start leaves running ones be
            if not await self._async_app_ready(target, False, data):
                if not requirement.start:
                    if ignored:
                        continue

                    raise AppError(f"{app_key} requires {target}: start it first")

                # an app in the middle of an update, recreate or removal is not
                # started from under it
                if target in self.busy:
                    raise AppError(
                        f"{app_key} requires {target}, which is changing; "
                        "try again when it is done"
                    )

                self.check_alone(target)
                await self._async_start_app(target, data, chain)
                started = True

            await self._async_wait_app(app_key, target, requirement, data)

    def requirement_states(
        self, definition: AppDefinition, data: DockerData, app_key: str | None = None
    ) -> list[dict]:
        """What an app requires, for the panel. `met` is None for what has to be
        looked at first (async_requirement_states): a port, a device, or whether an
        app runs that is not started for this one. `app_key`: an installed app."""
        ignored = self.get(app_key).ignored_requirements if app_key else []
        return [
            {
                "key": r.key,
                "kind": r.kind,
                "name": r.name,
                "required": r.required,
                "met": self._app_requirement_met(r, data) if r.app else None,
                "stopped": False,  # an app that is there, but has to be started
                "ignored": r.key in ignored,
            }
            for r in definition.requires
        ]

    def _app_requirement_met(
        self, requirement: Requirement, data: DockerData
    ) -> bool | None:
        if self.find_app(requirement.app, data) is None:
            return False

        return True if requirement.start else None

    async def async_requirement_states(
        self, definition: AppDefinition, data: DockerData, app_key: str | None = None
    ) -> list[dict]:
        """As requirement_states, with everything looked at once. A
        port that doesn't answer stays None while a required app is stopped: it
        can be the port of that app, which is started first."""
        states = self.requirement_states(definition, data, app_key)
        stopped = {
            target
            for target in self._required_apps(definition, data)
            if not await self._async_app_ready(target, False, data)
        }
        starting = bool(stopped)

        async def look(state: dict) -> None:
            if state["kind"] == "app" and state["met"] is None:
                state["stopped"] = self.find_app(state["name"], data) in stopped
                state["met"] = not state["stopped"]
            elif state["kind"] == "port":
                answers = await self._async_port_answers(state["name"])
                state["met"] = answers or (None if starting else False)
            elif state["kind"] == "device":
                try:
                    state["met"] = await self.async_device_exists(state["name"])
                except AppError as err:
                    _LOGGER.warning("%s", err)
                    state["met"] = False

        await asyncio.gather(*(look(state) for state in states))
        return states

    async def async_definition_to_install(
        self, store_app: StoreApp, app_key: str
    ) -> AppDefinition:
        """What a store app says about itself, with the changes of an earlier
        install in the folder: its compose.override.yaml is used again."""
        path = f"{self.store_paths(safe_id(app_key))[0]}/{OVERRIDE_FILE}"
        text = await self._read(path)

        def merged() -> AppDefinition:
            compose = safe_load(store_app.compose) or {}
            own = parse_override(text, path).get(DEFINITION_KEY)
            if own is not None:
                compose = merge(compose, {DEFINITION_KEY: own})

            return parse_definition(compose)

        return await self.hass.async_add_executor_job(merged)

    async def _async_unmet(
        self, store_app: StoreApp, app_key: str, ignore: bool
    ) -> list[str]:
        """The requirements a store app lacks before its install: refused, unless
        the user installs it anyway."""
        definition = await self.async_definition_to_install(store_app, app_key)
        if not definition.requires:
            return []

        states = await self.async_requirement_states(
            definition, await self.client.async_fetch()
        )
        unmet = [s for s in states if s["required"] and s["met"] is False]
        if unmet and not ignore:
            reasons = {
                "app": "which is not installed",
                "port": "which doesn't answer",
                "device": "which is not on the host",
            }
            missing = "; ".join(
                f"{s['name']}, {'which is stopped' if s['stopped'] else reasons[s['kind']]}"
                for s in unmet
            )
            raise AppError(
                f"{store_app.name} requires {missing}. Add what is missing, or "
                "install it anyway (ignore_requirements)"
            )

        return [s["key"] for s in unmet]

    def jobs_of(self, app_key: str) -> dict:
        """The jobs of an app, as its compose files define them."""
        return self.definitions.get(app_key, AppDefinition()).jobs

    def _steady_ids(self, app_key: str, data: DockerData) -> list[str] | None:
        """The containers that tell whether an app is ready: not its jobs. None
        for an app of jobs only: it is ready whenever its jobs can run."""
        containers = data.app_containers(app_key)
        own = steady(containers, self.jobs_of(app_key))
        if containers and not own:
            return None

        return [c.id for c in own]

    async def _async_app_ready(
        self, app_key: str, healthy: bool, data: DockerData
    ) -> bool:
        ids = self._steady_ids(app_key, data)
        if ids is None:
            return True

        inspects = [await self.client.async_container_inspect(i) for i in ids]
        return app_ready(inspects, healthy)

    @asynccontextmanager
    async def _waiting(self, app_key: str, what: str):
        """Shown on the app card while it waits. Kept apart from `busy`: a wait can
        overlap an operation of the app, and neither may end the other."""
        self.waiting[app_key] = f"waiting for {what}"
        self._notify()
        try:
            yield
        finally:
            self.waiting.pop(app_key, None)
            self._notify()

    def busy_label(self, app_key: str) -> str | None:
        """What the app is doing now, for the card and the status sensor."""
        return self.busy.get(app_key) or self.waiting.get(app_key)

    async def _async_wait_app(
        self, app_key: str, target: str, requirement, data: DockerData
    ) -> None:
        healthy = requirement.condition == "healthy"
        ids = self._steady_ids(target, data)
        if ids is None:
            return  # jobs only: nothing to wait for

        loop = asyncio.get_running_loop()
        deadline = loop.time() + requirement.timeout
        async with self._waiting(app_key, target):
            while True:
                inspects = [await self.client.async_container_inspect(i) for i in ids]
                if any(
                    ((i.get("State") or {}).get("Health") or {}).get("Status")
                    == "unhealthy"
                    for i in inspects
                ):
                    raise AppError(f"{target}, required by {app_key}, is unhealthy")

                if app_ready(inspects, healthy):
                    return

                if loop.time() > deadline:
                    raise AppError(
                        f"{target}, required by {app_key}, wasn't "
                        f"{requirement.condition} after {requirement.timeout} s"
                    )

                await asyncio.sleep(2)

    async def _async_port_answers(self, address: str) -> bool:
        host, _, port = address.rpartition(":")
        try:
            async with asyncio.timeout(3):
                _, writer = await asyncio.open_connection(host, int(port))
        except (OSError, TimeoutError):
            return False

        writer.close()
        return True

    async def _async_wait_port(self, app_key: str, requirement) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + requirement.timeout
        async with self._waiting(app_key, requirement.port):
            while not await self._async_port_answers(requirement.port):
                if loop.time() > deadline:
                    raise AppError(
                        f"{requirement.port}, required by {app_key}, doesn't answer"
                    )

                await asyncio.sleep(2)

    async def _async_wait_device(self, app_key: str, requirement: Requirement) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + requirement.timeout
        async with self._waiting(app_key, requirement.device):
            while not await self.async_device_exists(requirement.device):
                if loop.time() > deadline:
                    raise AppError(
                        f"{requirement.device}, required by {app_key}, is not "
                        f"there after {requirement.timeout} s"
                    )

                await asyncio.sleep(5)

    # --- the host ---

    async def async_probe(self, device: str | None = None) -> str:
        """What the Docker host has (PROBE_SCRIPT lines). Read in a short-lived
        helper container, on the Docker host; Home Assistant's own image has the
        shell. When Home Assistant is no container, it is the host: read here."""
        image = ((self.self_inspect or {}).get("Config") or {}).get("Image")
        if not image:
            return await self.hass.async_add_executor_job(local_probe, device)

        container_id = await self.client.async_container_create(
            None,
            {
                "Image": image,
                "Entrypoint": ["sh", "-c"],
                "Cmd": [PROBE_SCRIPT],
                "Env": [f"DEVICE={device}"] if device else [],
                "Labels": {LABEL_HELPER: PROBE_HELPER},
                "HostConfig": {
                    "Binds": ["/dev:/host/dev:ro"],
                    "NetworkMode": "none",
                    "MaskedPaths": PROBE_MASKED_PATHS,
                },
            },
        )
        try:
            await self.client.async_container_action(container_id, "start")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 30
            while (
                (await self.client.async_container_inspect(container_id)).get("State")
                or {}
            ).get("Running"):
                if loop.time() > deadline:
                    raise AppError("the host check didn't finish in 30 s")

                await asyncio.sleep(0.5)

            return await self.client.async_container_logs(container_id, tail="all")
        finally:
            try:
                await self.client.async_container_remove(container_id)
            except DockerError as err:
                _LOGGER.debug("Host check container left: %s", err)

    async def async_device_exists(self, device: str) -> bool:
        try:
            return probe_found_device(await self.async_probe(device))
        except (AppError, DockerError) as err:
            raise AppError(f"can't check {device} on the host: {err}") from err

    async def async_hardware(self) -> set[str]:
        """The host's hardware as variant conditions (chip:rockchip, gpu:nvidia);
        read once."""
        if self._hardware is None:
            info = await self.client.async_info()
            try:
                probe = await self.async_probe()
            except (AppError, DockerError) as err:
                # Docker's own facts still tell the architecture and NVIDIA
                _LOGGER.warning("Can't read the host's hardware: %s", err)
                probe = ""

            self._hardware = hardware_facts(info, probe)

        return self._hardware

    async def async_facts(self, definition: AppDefinition) -> set[str] | None:
        """The host's hardware, for an app whose services have variants; None when
        it has none, or when Docker doesn't tell."""
        if not definition.groups:
            return None

        try:
            return await self.async_hardware()
        except (AppError, DockerError) as err:
            _LOGGER.warning("Can't read the host's hardware: %s", err)
            return None

    async def async_recreate(self, app: AppInfo, data: DockerData, pull: bool) -> None:
        async with self._operation(app.key, "recreate"):
            model = await self.async_load_model(app)
            await self._async_apply(app.key, model, data, pull=pull, force=not pull)

    def dependents(self, app_key: str, data: DockerData) -> list[str]:
        """The running apps that require this one: an update stops them."""
        return [
            key
            for key in self.required_by(data).get(app_key, [])
            if key != self.self_app
            and any(
                c.running for c in steady(data.app_containers(key), self.jobs_of(key))
            )
        ]

    @asynccontextmanager
    async def _dependents_stopped(self, app_key: str, data: DockerData):
        """Stop the running apps that require this one while it changes, and
        start them again after, also when the change failed (and was rolled back):
        an app that loses what it requires half way can keep broken connections.
        Home Assistant's own update ends this code: it is done alone."""
        stopped = [] if app_key == self.self_app else self.dependents(app_key, data)
        for key in stopped:
            _LOGGER.info("%s: stopped while %s changes", key, app_key)
            await asyncio.gather(
                *(
                    self.engine.async_stop(c.id)
                    for c in data.app_containers(key)
                    if c.running
                )
            )

        try:
            yield
        finally:
            for key in stopped:
                try:
                    await self._async_start_app(key, await self.client.async_fetch())
                except (AppError, ComposeError, DockerError) as err:
                    _LOGGER.warning(
                        "%s didn't start again after %s changed: %s", key, app_key, err
                    )

    async def async_restart_early_starters(self, data: DockerData) -> list[str]:
        """After a reboot Docker starts every app at once: an app can come up
        before what it requires is ready, and stay broken (no database at its
        start). Such an app is restarted once, after what it requires is ready."""
        restarted = []
        for key, definition in list(self.definitions.items()):
            if key in self.busy or key in self.waiting or key == self.self_app:
                continue

            own = steady(data.app_containers(key), definition.jobs)
            for requirement in definition.requires:
                target = (
                    self.find_app(requirement.app, data) if requirement.app else None
                )
                if target is None:
                    continue

                ready_at = started_early(
                    own,
                    steady(data.app_containers(target), self.jobs_of(target)),
                    requirement.condition == "healthy",
                )
                if ready_at is None or (key, ready_at) in self._restarted:
                    continue

                self._restarted.add((key, ready_at))
                _LOGGER.info("%s started before %s was ready: restarting", key, target)
                try:
                    await self.async_app_action(key, data, "restart")
                except (AppError, DockerError) as err:
                    _LOGGER.warning("%s didn't restart: %s", key, err)
                else:
                    restarted.append(key)

                break

        return restarted

    async def async_sync_mqtt(self, data: DockerData) -> list[str]:
        """The MQTT broker settings changed: the apps that use it get the new
        values in their .env, and the running ones are recreated with them. A
        hand-written app gets them only where its .env has the variables."""
        changed = []
        for key, definition in list(self.definitions.items()):
            app = data.apps.get(key)
            broker = mqtt_values(self.hass, definition.mqtt)
            if app is None or not broker or not app.working_dir:
                continue

            settings = self.get(key)
            env_path = f"{app.working_dir}/.env"
            try:
                text = await self._read(env_path)
            except AppError:
                continue  # not mounted: not ours to change

            env = parse_env_file(text or "")
            wanted = {
                name: value
                for name, value in broker.items()
                if (settings.store or name in env) and env.get(name) != value
            }
            if not wanted:
                continue

            async with self._operation(key, "update"):
                await self._write(env_path, set_env_values(text, wanted))
                if settings.store:
                    settings.store["values"] = {
                        **(settings.store.get("values") or {}),
                        **wanted,
                    }
                    await self.async_save()

                if any(c.running for c in data.app_containers(key)):
                    await self._async_apply(
                        key, await self.async_load_model(app), data, pull=False
                    )

            changed.append(key)
            _LOGGER.info("%s: the new MQTT broker settings are in use", key)

        return changed

    async def async_update(
        self, app: AppInfo, update: AppUpdate, data: DockerData
    ) -> None:
        """Install the pending update of a managed app as one package. The apps
        that require it are stopped meanwhile."""
        if update.store_app is not None:
            # access is checked by the install, against what the user allowed
            async with self._dependents_stopped(app.key, data):
                await self.async_install_store_app(
                    update.store_app, app_key=app.key, is_update=True, data=data
                )

            return

        if update.blocked:
            raise AppError(update.blocked)

        if not update.targets:
            raise AppError("no update available")

        changes = {t.service: t.latest for t in update.targets if t.kind == "tag"}
        async with self._dependents_stopped(app.key, data):
            await self._async_change_tags(
                app,
                changes,
                update.installed_version,
                data,
                [t.service for t in update.targets],
            )

    async def async_update_services(
        self, app: AppInfo, services: list[str], tag: str | None, data: DockerData
    ) -> dict[str, str]:
        """Update single services (also untracked ones) to a tag or their newest tag."""
        images = self.service_images(app.key, data)
        changes: dict[str, str] = {}
        for service in services:
            if service not in images:
                raise AppError(f"service {service} not found in {app.key}")

            if tag:
                changes[service] = tag
                continue

            result = await self._async_check_service(
                service, images[service][0], self.get(app.key)
            )
            if result.has_update:
                # a digest update keeps the tag; the pull brings the new image
                changes[service] = result.latest if result.kind == "tag" else ""

        if not changes:
            raise AppError("the services are up to date")

        # the backup is named after the tags now in use, so it can be rolled back to
        before = ", ".join(
            f"{service} {split_image(images[service][0])[1] or 'latest'}"
            for service in changes
        )
        async with self._dependents_stopped(app.key, data):
            await self._async_change_tags(
                app,
                {s: t for s, t in changes.items() if t},
                before,
                data,
                list(changes),
            )

        return changes

    async def _async_change_tags(
        self,
        app: AppInfo,
        changes: dict[str, str],
        version: str | None,
        data: DockerData,
        services: list[str] | None = None,
    ) -> None:
        """Edit image tags, back up, pull and up; roll back when containers fail.

        Only `services` (the ones updated, also by digest) and the ones whose image
        changes with them (a shared .env version) are pulled and recreated.
        """
        async with self._operation(app.key, "update"):
            env_path = f"{app.working_dir}/.env"
            originals = {f: await self._read(f) for f in app.config_files}
            env_text = await self._read(env_path)

            working = {f: c for f, c in originals.items() if c is not None}
            env_now = env_text
            env_values: dict[str, tuple[str, str]] = {}
            for service, tag in changes.items():
                try:
                    edit = update_service_tag(
                        working,
                        env_path if env_text is not None else None,
                        env_now,
                        service,
                        tag,
                    )
                except ValueError as err:
                    raise AppError(str(err)) from err

                if edit.env_var:
                    name, value = edit.env_var
                    other = env_values.setdefault(name, (service, value))
                    if other[1] != value:
                        raise AppError(
                            f"{other[0]} and {service} share ${name} but need "
                            f"{other[1]} and {value}; update them by hand"
                        )

                working[edit.file] = edit.content
                env_now = edit.env_content or env_now

            changed = {f: c for f, c in working.items() if c != originals.get(f)}
            if env_now != env_text:
                changed[env_path] = env_now

            # parse before touching anything
            model = await self.async_load_model(app, overrides=changed)
            only = None
            if services is not None:
                now = await self.async_load_model(app)
                only = sorted(
                    set(services)
                    | {
                        name
                        for name, spec in model.services.items()
                        if spec.get("image")
                        != (now.services.get(name) or {}).get("image")
                    }
                )

            entry = await self._async_backup(
                app, [*app.config_files, env_path], version
            )
            for path, content in changed.items():
                await self._write(path, content)

            started: list[str] = []
            try:
                await self._async_apply(
                    app.key,
                    model,
                    data,
                    pull=True,
                    started=started,
                    backup=entry,
                    only=only,
                )
                if not self.self_service(data, app.key):
                    await self._async_wait_healthy(
                        model.project, jobs=set(model.definition.jobs)
                    )
            except (ComposeError, DockerError, AppError) as err:
                # an app that keeps no data can always go back
                if started and await self._async_keeps_data(model.project, started):
                    raise update_kept(app.name, err) from err

                raise await self._async_undo_update(
                    app, entry, data, err, only
                ) from err

            _LOGGER.info("Updated %s: %s", app.key, changes)

    async def _async_keeps_data(self, project: str, services: list[str]) -> bool:
        """Whether a started service can write to a volume or folder: also the
        volumes an image declares itself (postgres, mariadb), which compose files
        don't name. Unknown counts as yes."""
        try:
            containers = await self.engine.project_containers(project)
        except DockerError:
            return True

        return any(
            mount.get("RW", True)
            for raw in containers
            if (raw.get("Labels") or {}).get(LABEL_SERVICE) in services
            for mount in raw.get("Mounts") or []
        )

    async def _async_wait_healthy(
        self,
        project: str,
        services: list[str] | None = None,
        jobs: set[str] | None = None,
    ) -> None:
        """Wait until every container of the project (or of these services) runs
        and is healthy; jobs run on their schedule, so they don't count."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HEALTH_TIMEOUT
        while True:
            waiting = []
            for raw in await self.engine.project_containers(project):
                service = (raw.get("Labels") or {}).get(LABEL_SERVICE)
                if services is not None and service not in services:
                    continue  # stopped by the user, or turned off: not started now

                if jobs and service in jobs:
                    continue

                status = raw.get("Status", "")
                health = health_from_status(status)
                if health == "unhealthy":
                    raise AppError(f"{service} is unhealthy")

                if raw.get("State") in ("exited", "dead") and "(0)" not in status:
                    raise AppError(f"{service} stopped: {status}")

                if raw.get("State") != "running" or health == "starting":
                    waiting.append(service)

            if not waiting:
                return

            if loop.time() > deadline:
                raise AppError(f"not healthy in time: {', '.join(waiting)}")

            await asyncio.sleep(5)

    async def _async_wait_steady(self, project: str, services: list[str]) -> None:
        """Wait until these services, started just now, are healthy and stay up."""
        await self._async_wait_healthy(project, services)
        await asyncio.sleep(STEADY_TIME)
        for raw in await self.engine.project_containers(project):
            service = (raw.get("Labels") or {}).get(LABEL_SERVICE)
            if service not in services:
                continue

            # its restart policy starts it again and again
            inspect = await self.client.async_container_inspect(raw["Id"])
            if inspect.get("RestartCount"):
                raise AppError(f"{service} stopped right after its start")

        await self._async_wait_healthy(project, services)

    async def _async_backup(
        self,
        app: AppInfo,
        paths: list[str],
        version: str | None,
        store: dict | None = None,
    ) -> dict:
        """Copy the files into the app history; keeps the newest HISTORY_KEEP."""
        now = datetime.now(UTC)
        # a rollback picks a backup by its version: several packages of one
        # version (revisions) need names of their own
        taken = set(self.history_versions(app.key))
        if version in taken and (store or {}).get("package_version"):
            version = f"{version} (package {store['package_version']})"

        number = 2
        unique = version
        while unique in taken:
            unique = f"{version} ({number})"
            number += 1

        version = unique
        safe = "".join(
            c if c.isalnum() or c in ".-_" else "_" for c in (version or "unknown")
        )
        base = f"{app.working_dir}/{META_DIR}/history/{now:%Y%m%d%H%M%S}-{safe}"
        folder = base

        def backup() -> list[str]:
            nonlocal folder
            # two backups in one second (a rollback right after an update) must
            # not share a folder: the second would overwrite the first
            number = 1
            while os.path.lexists(self.local_path(folder)):
                number += 1
                folder = f"{base}-{number}"

            return [
                path
                for path in paths
                if copy_file(
                    self.local_path(path),
                    self.local_path(f"{folder}/{PurePosixPath(path).name}"),
                    self.owner,
                )
            ]

        files = await self.hass.async_add_executor_job(backup)  # chooses the folder
        entry = {
            "version": version,
            "dir": folder,
            "time": now.isoformat(),
            "files": files,
            "store": store,
        }
        settings = self.settings.setdefault(app.key, AppSettings())
        settings.history.insert(0, entry)
        for old in settings.history[HISTORY_KEEP:]:
            if local := self.paths.to_local(old["dir"]):
                await self.hass.async_add_executor_job(remove_tree, local)

        settings.history = settings.history[:HISTORY_KEEP]
        await self.async_save()
        return entry

    async def _async_restore(
        self,
        app: AppInfo,
        entry: dict,
        data: DockerData,
        only: list[str] | None = None,
    ) -> None:
        """Put back the files of a backup and bring the app up with them; with
        `only`, just those services change (undoing an update of them)."""

        def restore():
            for path in entry["files"]:
                source = f"{entry['dir']}/{PurePosixPath(path).name}"
                copy_file(self.local_path(source), self.local_path(path), self.owner)

        await self.hass.async_add_executor_job(restore)
        if (override := self.override_path(app)) and override not in entry["files"]:
            # a service the earlier version doesn't have (an optional one turned on)
            await self._async_drop_gone_services(
                app.key, override, await self._async_package_services(app, override)
            )

        settings = self.get(app.key)
        if entry.get("store"):
            settings.store = entry["store"]
            await self.async_save()

        await self._async_apply(
            app.key, await self.async_load_model(app), data, False, only=only
        )
        # out of the history only now: when the app doesn't come up with it, the
        # user can try again from the update entity
        settings.history = [h for h in settings.history if h is not entry]
        await self.async_save()
        await self._async_remove_backup(entry)

    async def _async_remove_backup(self, entry: dict) -> None:
        """The folder of a backup that is out of the history: its files are in use
        again, and nothing points to it any more."""
        if any(
            h.get("dir") == entry["dir"]
            for settings in self.settings.values()
            for h in settings.history
        ):
            return  # still a backup in the history (from before folders were unique)

        if local := self.paths.to_local(entry["dir"]):
            await self.hass.async_add_executor_job(remove_tree, local)

    async def _async_undo_update(
        self,
        app: AppInfo,
        entry: dict,
        data: DockerData,
        err: Exception,
        only: list[str] | None = None,
    ) -> AppError:
        """Put back the backup of a failed update; the error to raise tells how
        that went, with the reason the update failed."""
        try:
            await self._async_restore(app, entry, data, only)
        except (AppError, ComposeError, DockerError, OSError) as undo:
            version = entry.get("version") or "the earlier version"
            _LOGGER.error("%s: putting back %s failed: %s", app.key, version, undo)
            return UpdateKeptError(
                f"{app.name}: the update failed: {err}. Putting back {version} "
                f"failed too: {undo}. Fix the cause, then roll back to {version}."
            )

        return AppError(f"update failed and was rolled back: {err}")

    async def async_rollback(
        self,
        app: AppInfo,
        version: str,
        data: DockerData,
        current: str | None = None,
    ) -> None:
        """Bring back the files of an earlier version. The files now in use are
        backed up first (as `current`), so hand edits stay and the user can go
        forward again. When the earlier version doesn't come up, the rollback is
        undone: the app stays on the version it had, for the user to fix."""
        settings = self.get(app.key)
        entry = next((h for h in settings.history if h.get("version") == version), None)
        if entry is None:
            raise AppError(f"no backup of version {version}")

        async with (
            self._dependents_stopped(app.key, data),
            self._operation(app.key, "rollback"),
        ):
            # out of the history first, so the backup below can't prune it
            index = settings.history.index(entry)
            settings.history.remove(entry)
            store = dict(settings.store) if settings.store else None
            now = await self._async_backup(
                app,
                [*app.config_files, f"{app.working_dir}/.env"],
                current or (store or {}).get("version") or "before rollback",
                store,
            )
            try:
                await self._async_restore(app, entry, data)
            except (AppError, ComposeError, DockerError, OSError) as err:
                try:
                    await self._async_restore(app, now, data)
                except (AppError, ComposeError, DockerError, OSError) as undo:
                    _LOGGER.error("%s can't be put back as it was: %s", app.key, undo)

                settings.history.insert(index, entry)
                await self.async_save()
                raise AppError(
                    f"rollback to {version} failed: {err}. {app.name} stays on the "
                    "version it had."
                ) from err

    # --- settings ---

    def override_path(self, app: AppInfo) -> str | None:
        """The compose.override.yaml of an app, when the app uses one."""
        path = f"{app.working_dir}/{OVERRIDE_FILE}"
        return path if path in app.config_files else None

    async def async_environment(self, app: AppInfo) -> dict:
        """Environment variables of each service, as compose resolves them; the ones
        the user added (`custom`: only in compose.override.yaml); and the app's own
        ones the user changed, with the app's value (`changed`), to reset them."""
        model = await self.async_load_model(app)
        environment = {
            name: as_mapping(service.get("environment"))
            for name, service in model.services.items()
        }
        base = environment
        if path := self.override_path(app):
            without = await self.async_load_model(
                app, overrides={path: "services: {}\n"}
            )
            base = {
                name: as_mapping(service.get("environment"))
                for name, service in without.services.items()
            }

        return {
            "services": environment,
            "custom": {
                name: [key for key in env if key not in base.get(name, {})]
                for name, env in environment.items()
            },
            "changed": {
                name: {
                    key: app_value
                    for key, app_value in base.get(name, {}).items()
                    if key in env and env[key] != app_value
                }
                for name, env in environment.items()
            },
        }

    async def async_set_environment(
        self,
        app: AppInfo,
        service: str,
        values: dict[str, str],
        data: DockerData,
        remove: list[str] | None = None,
    ) -> None:
        """Change, add or remove environment variables of a service and recreate it.
        Removing one from the override puts back the value of the app's compose file,
        if it has one."""

        def change(spec: dict, _override: dict) -> None:
            environment = as_mapping(spec.get("environment"))
            # first: one that is removed and added again gets its new value
            for key in remove or []:
                environment.pop(key, None)

            # a literal `$` would start a variable in compose
            environment.update(
                {key: str(value).replace("$", "$$") for key, value in values.items()}
            )
            if environment:
                spec["environment"] = environment
            else:
                spec.pop("environment", None)

        await self._async_edit_override(app, service, change, data)

    async def async_volumes(self, app: AppInfo) -> dict:
        """Mounts of each service (`yours` marks the ones from compose.override.yaml)
        and the folder each service keeps its work in."""
        model = await self.async_load_model(app)
        path = self.override_path(app)
        override = untag(load_yaml(await self._read(path) or "") or {}) if path else {}
        yours = {
            name: {
                entry["target"]
                for volume in (spec or {}).get("volumes") or []
                if (entry := mount_entry(volume, model))
            }
            for name, spec in (override.get("services") or {}).items()
        }
        return {
            "services": {
                name: [
                    {**entry, "yours": entry["target"] in yours.get(name, set())}
                    for volume in service.get("volumes") or []
                    if (entry := mount_entry(volume, model))
                ]
                for name, service in model.services.items()
            },
            # where new folders go by default (code-server and the like set one)
            "workspaces": {
                name: as_mapping(service.get("environment")).get("DEFAULT_WORKSPACE")
                for name, service in model.services.items()
            },
        }

    async def async_set_volumes(
        self, app: AppInfo, service: str, mounts: list[dict], data: DockerData
    ) -> None:
        """Set all mounts of a service and recreate it.

        Mounts that differ from the app's compose files go to compose.override.yaml.
        The app's own mounts stay: without them the app can lose its data.
        """
        path = self.override_path(app)
        if path is None:
            raise AppError(f"{app.key} has no {OVERRIDE_FILE} to keep changes in")

        base = await self.async_load_model(
            replace(app, config_files=[f for f in app.config_files if f != path])
        )
        if service not in base.services:
            raise AppError(f"service {service} not found in {app.key}")

        current = {
            entry["target"]: (entry["source"], entry["read_only"])
            for volume in base.services[service].get("volumes") or []
            if (entry := mount_entry(volume, base))
        }
        wanted = [
            {
                "source": str(m.get("source") or "").strip() or None,
                "target": str(m.get("target") or "").strip(),
                "read_only": bool(m.get("read_only")),
            }
            for m in mounts
        ]
        targets = [m["target"] for m in wanted]
        if len(set(targets)) != len(targets):
            raise AppError("each path in the app can be used only once")

        changed = [
            m
            for m in wanted
            if current.get(m["target"]) != (m["source"], m["read_only"])
        ]
        for mount in changed:
            check_mount(mount)

        if missing := sorted(set(current) - set(targets)):
            raise AppError(
                f"folders that come with the app can't be removed: {', '.join(missing)}"
            )

        external = sorted(
            {
                m["source"]
                for m in changed
                if m["source"]
                and not m["source"].startswith("/")
                and m["source"] not in base.volumes
            }
        )

        def change(spec: dict, override: dict) -> None:
            if changed:
                spec["volumes"] = [mount_text(m) for m in changed]
            else:
                spec.pop("volumes", None)

            if external:
                # by its own name: a volume of another app is used as it is, a new
                # one is created (external would refuse it)
                volumes = override.get("volumes") or {}
                for name in external:
                    volumes[name] = {"name": name}

                override["volumes"] = volumes

        await self._async_edit_override(app, service, change, data)

    async def async_prune_volumes(self, data: DockerData) -> dict:
        """Remove the volumes no container uses, running or stopped, except those of
        an installed app that has no containers now: a project taken down with
        `docker compose down`, or a store app removed keeping its data. Its volumes
        are its data; they go with the app (uninstall with its data)."""
        installed = {app.project for app in data.apps.values()} | set(self.settings)
        if local := self.paths.to_local(self.apps_root):
            installed |= await self.hass.async_add_executor_job(compose_projects, local)

        df = await self.client.async_system_df()
        removed, space = 0, 0
        for volume in df.get("Volumes") or []:
            usage = volume.get("UsageData") or {}
            project = (volume.get("Labels") or {}).get(LABEL_PROJECT)
            # -1: Docker didn't count the containers, so it counts as used
            if usage.get("RefCount", -1) != 0 or (project and project in installed):
                continue

            try:
                await self.client.async_volume_remove(volume["Name"])
            except DockerError as err:
                if err.status == 409:  # a container started using it meanwhile
                    continue

                raise

            removed += 1
            space += max(usage.get("Size", 0), 0)

        self._volumes_cache = None
        return {"space_reclaimed": space, "removed": removed}

    async def async_volume_suggestions(self, data: DockerData) -> dict:
        """Folders and volumes to offer when adding a mount to an app.

        The folders of Home Assistant and of other containers come from data that
        is already known; the Docker volume list is cached for a minute.
        """
        if self._volumes_cache is None or self._volumes_cache[1] < time.monotonic():
            self._volumes_cache = (
                await self.client.async_volumes(),
                time.monotonic() + VOLUMES_CACHE_SECONDS,
            )

        apps: dict[str, dict[str, str]] = {}
        for container in data.containers.values():
            if container.id == self.self_container_id:
                continue  # listed as the Home Assistant folders already

            for mount in container.mounts:
                if mount["type"] == "bind" and not system_path(mount["source"]):
                    apps.setdefault(container.app_key, {})[mount["source"]] = mount[
                        "target"
                    ]

        return {
            "home_assistant": [
                {"source": source, "target": target}
                for source, target in self.paths.mounts
                if not system_path(source)
            ],
            "volumes": sorted(
                (
                    {
                        "source": volume["Name"],
                        "app": (volume.get("Labels") or {}).get(LABEL_PROJECT),
                    }
                    for volume in self._volumes_cache[0]
                    # anonymous volumes have long random names
                    if not re.fullmatch(r"[0-9a-f]{64}", volume["Name"])
                ),
                key=lambda v: v["source"],
            ),
            "apps": {
                key: [{"source": s, "target": t} for s, t in sorted(mounts.items())]
                for key, mounts in sorted(apps.items())
            },
        }

    async def _async_edit_override(
        self,
        app: AppInfo,
        service: str,
        change: Callable[[dict, dict], None],
        data: DockerData,
    ) -> None:
        """Change the service spec in compose.override.yaml and recreate; put the
        file back when that fails.

        The override keeps changes across package updates. Its comments are not
        kept, except the header.
        """

        def edit(override: dict) -> None:
            services = override["services"] = override.get("services") or {}
            spec = services[service] = services.get(service) or {}
            change(spec, override)

        def check(model: ComposeModel) -> None:
            if service not in model.services:
                raise AppError(f"service {service} not found in {app.key}")

        await self._async_change_override(app, edit, data, check)

    async def _async_change_override(
        self,
        app: AppInfo,
        edit: Callable[[dict], None],
        data: DockerData,
        check: Callable[[ComposeModel], None] | None = None,
        turned_off: set[str] | None = None,
        wait_for: list[str] | None = None,
    ) -> None:
        """Edit compose.override.yaml and bring the app up with it; put the file
        back when that fails, or when a service of `wait_for` doesn't come up healthy.
        The containers of `turned_off` services are removed (their data stays)."""
        path = self.override_path(app)
        if path is None:
            raise AppError(f"{app.key} has no {OVERRIDE_FILE} to keep changes in")

        async with self._operation(app.key, "update"):
            original = await self._read(path)
            override = load_yaml(original or "") or {}
            edit(override)
            content = OVERRIDE_HEADER + yaml.dump(
                override, Dumper=ComposeDumper, sort_keys=False, allow_unicode=True
            )
            model = await self.async_load_model(app, overrides={path: content})
            if check:
                check(model)

            await self._write(path, content)
            try:
                await self._async_apply(app.key, model, data, pull=False)
                if wait_for:
                    await self._async_wait_steady(model.project, wait_for)
            except (ComposeError, DockerError, AppError):
                try:
                    if original is None:
                        await self.hass.async_add_executor_job(
                            remove_file, self.local_path(path)
                        )
                    else:
                        await self._write(path, original)

                    await self._async_apply(
                        app.key, await self.async_load_model(app), data, pull=False
                    )
                except (ComposeError, DockerError, AppError, OSError) as err:
                    _LOGGER.error("%s can't be put back as it was: %s", app.key, err)

                raise

            if turned_off:
                await self._async_remove_services(model.project, turned_off)

    async def _async_remove_services(self, project: str, services: set[str]) -> None:
        """Remove the containers of services turned off; their volumes stay. Other
        profile services (started with `docker compose --profile`) are left alone."""
        for raw in await self.engine.project_containers(project):
            if (raw.get("Labels") or {}).get(LABEL_SERVICE) in services:
                await self.engine.async_remove(raw["Id"])

    # --- MQTT connect ---

    async def _async_connect_mqtt(
        self, path: str, definition: AppDefinition, main: str | None
    ) -> None:
        """Give the app's service the broker variables from .env, unless the user
        set them in the override already. A broker on Home Assistant's own host is
        reached by an app on a bridge network at host.docker.internal."""
        mqtt = definition.mqtt
        broker = mqtt_values(self.hass, mqtt)
        if not broker:
            if mqtt:
                _LOGGER.warning(
                    "%s wants MQTT, but the MQTT integration is not set up",
                    definition.info.get("title") or path,
                )

            return

        service = mqtt.get("service") or main or next(iter(definition.services), None)
        if service not in definition.services:
            # a name the app gets wrong would add a service with no image
            _LOGGER.warning("MQTT: service %s not found in the app", service)
            return

        names = {k: v for k, v in mqtt.items() if k != "service"}

        def edit(override: dict) -> bool:
            services = override["services"] = override.get("services") or {}
            spec = services[service] = services.get(service) or {}
            environment = as_mapping(spec.get("environment"))
            if all(name in environment for name in names.values()):
                return False

            for name in names.values():
                environment.setdefault(name, f"${{{name}}}")

            spec["environment"] = environment
            if broker[names["host"]] == HOST_GATEWAY:
                hosts = spec.get("extra_hosts") or []
                if f"{HOST_GATEWAY}:host-gateway" not in hosts:
                    spec["extra_hosts"] = [*hosts, f"{HOST_GATEWAY}:host-gateway"]

            return True

        await self._async_edit_override_file(path, edit)

    async def _async_edit_override_file(
        self, path: str, edit: Callable[[dict], bool]
    ) -> None:
        """Read, change and write compose.override.yaml, without bringing the app
        up; `edit` returns whether it changed anything. Parsing YAML takes a
        while: not in the loop."""

        def run() -> None:
            local = self.local_path(path)
            override = parse_override(read_text(local), path)
            if edit(override):
                content = OVERRIDE_HEADER + yaml.dump(
                    override, Dumper=ComposeDumper, sort_keys=False, allow_unicode=True
                )
                write_text(local, content, is_private(path), self.owner)

        await self.hass.async_add_executor_job(run)

    async def _async_package_services(self, app: AppInfo, override: str) -> set[str]:
        """The services of an app's compose files, without its override."""
        services: set[str] = set()
        for path in app.config_files:
            if path != override:
                text = await self._read(path) or ""
                services.update(
                    await self.hass.async_add_executor_job(parse_services, text)
                )

        return services

    async def _async_drop_gone_services(
        self, app_key: str, path: str, services: set[str]
    ) -> None:
        """An update can drop or rename a service: its settings in the override
        (an optional service's choice, MQTT variables, the user's own changes)
        would then describe a service with no image, which `docker compose` and
        this integration refuse. A service of the user's own, with an image, stays.
        When the variant that ran is gone, the default one runs."""
        known = self.definitions.get(app_key, AppDefinition()).services

        def edit(override: dict) -> bool:
            own = override.get("services") or {}
            gone = [
                name
                for name, spec in own.items()
                if name not in services
                and not (isinstance(spec, dict) and spec.get("image"))
            ]
            for name in gone:
                _LOGGER.info("%s: dropped settings of removed service %s", path, name)
                ran = is_on({}, own.pop(name) or {})
                variant = known[name].variant if name in known else None
                if ran and variant and variant.of in services:
                    choose_service(override, variant.of, True, False)

            return bool(gone)

        await self._async_edit_override_file(path, edit)

    # --- optional services ---

    async def _async_store_choices(
        self,
        path: str,
        definition: AppDefinition,
        wanted: dict[str, bool] | None,
        is_update: bool,
        installed: set[str],
        variants: dict[str, bool],
    ) -> None:
        """Optional services on install: the user's choice, else the app's default.
        An update keeps the state of the services it had; an optional service new
        in it starts off when that is its default. `variants` says which services of
        the variant groups run."""
        services = definition.services
        if is_update:
            plan = {
                name: False
                for name, on in default_choices(definition).items()
                if not on and not services[name].profiles and name not in installed
            }
        else:
            plan = {**default_choices(definition), **(wanted or {})}

        plan |= variants
        if not plan:
            return

        def edit(override: dict) -> bool:
            for name, on in plan.items():
                choose_service(override, name, on, services[name].profiles)

            return True

        await self._async_edit_override_file(path, edit)

    async def async_services(
        self, app: AppInfo, language: str | None = None
    ) -> list[dict]:
        model = await self.async_load_model(app)
        return service_list(model, language, await self.async_facts(model.definition))

    async def async_service_variables(self, app: AppInfo) -> list[dict]:
        """The install variables of a store app that belong to its optional
        services, with their values now: asked when such a service is turned on."""
        store = self.get(app.key).store
        if not store:
            return []

        values = store.get("values") or {}
        return [
            {**asdict(v), "value": values.get(v.key)}
            for v in await self._async_store_variables(app.key)
            if v.services is not None and v.type != "random"
        ]

    async def _async_store_variables(self, app_key: str) -> list:
        """The variables of the installed package, from its manifest."""
        path = f"{self.store_paths(app_key)[0]}/{META_DIR}/manifest.json"
        try:
            manifest = json.loads(await self._read(path) or "{}")
        except (AppError, OSError, ValueError):
            return []

        items = manifest.get("variables") if isinstance(manifest, dict) else None
        known = {f.name for f in fields(StoreVariable)}
        return [
            StoreVariable(**{k: v for k, v in item.items() if k in known})
            for item in items or []
            if isinstance(item, dict) and item.get("key")
        ]

    async def async_set_services(
        self,
        app: AppInfo,
        wanted: dict[str, bool],
        data: DockerData,
        values: dict[str, str] | None = None,
        variants: dict[str, str] | None = None,
        allow_host_access: bool = False,
        allowed_access: list[str] | None = None,
    ) -> None:
        """Turn optional services on or off; kept in compose.override.yaml. A
        service turned off is removed, its data stays for when it is on again.
        The variables of a store app's services turned on (`values`) go to its
        .env first; a required one without a value is refused. `variants` are the
        variants to run ({service: variant}); a service turned on without one gets
        the one for the host. Host access that a variant of a store app adds needs
        `allow_host_access`, as on install."""
        path = self.override_path(app)
        base = await self.async_load_model(
            replace(app, config_files=[f for f in app.config_files if f != path])
        )
        model = await self.async_load_model(app)
        definition = model.definition
        check_choices(definition, wanted, variants)
        current = {s["name"]: s for s in await self.async_services(app)}
        groups = {*wanted, *(variants or {})} & definition.groups.keys()
        for name in groups:
            if not wanted.get(name, current[name]["on"]):
                wanted = {**wanted, name: False}
                if name in (variants or {}):
                    raise AppError(f"{name} is off: turn it on to choose its variant")

        chosen = chosen_variants(
            definition,
            wanted,
            # the one that runs, unless the user chooses another
            {
                **{n: s["variant"] for n, s in current.items() if s.get("variant")},
                **(variants or {}),
            },
            await self.async_facts(definition),
        )
        plan = {name: on for name, on in wanted.items() if name not in groups} | {
            member: chosen[member]
            for name in groups
            for member in definition.groups[name].values()
        }
        started = [n for n, on in plan.items() if on and n not in model.services]
        added = [n for n in started if n in chosen]
        access = await self._async_variant_access(app, model, plan) if added else []
        if access and not (
            allow_host_access
            and (allowed_access is None or set(access) <= set(allowed_access))
        ):
            raise HostAccessError(app.name, access, update=True)

        # a service that runs already is asked nothing
        await self._async_service_values(
            app,
            {n: on for n, on in plan.items() if n in wanted or n in added},
            values or {},
        )

        def edit(override: dict) -> None:
            for name, on in plan.items():
                choose_service(override, name, on, name in base.inactive)

        await self._async_change_override(
            app,
            edit,
            data,
            turned_off={n for n, on in plan.items() if not on},
            wait_for=added,
        )
        settings = self.get(app.key)
        if access and settings.store:
            allowed = await self._async_allowed_access(app.key)
            settings.store["access"] = sorted({*allowed, *access})
            await self.async_save()

    async def _async_variant_access(
        self, app: AppInfo, model: ComposeModel, plan: dict[str, bool]
    ) -> list[str]:
        """The host access a store app gets with these services on, beyond what the
        user allowed."""
        if not self.get(app.key).store:
            return []

        on = {*model.services} - {n for n, o in plan.items() if not o}
        on |= {n for n, o in plan.items() if o}
        allowed = await self._async_allowed_access(app.key)
        app_dir = self.store_paths(app.key)[0]
        compose = await self._read(f"{app_dir}/compose.yaml") or ""
        env = parse_env_file(await self._read(f"{app_dir}/.env") or "")
        stopped = stopped_variants(model.definition, on)
        access = await self.hass.async_add_executor_job(
            self._access, compose, env, app.key, stopped
        )
        return [a for a in access if a not in allowed]

    async def async_variants_access(self, app: AppInfo) -> dict[str, dict[str, list]]:
        """The access each variant of a store app's services adds, beyond what the
        user allowed: {service: {variant: access}}."""
        if not self.get(app.key).store:
            return {}

        app_dir = self.store_paths(app.key)[0]
        compose = await self._read(f"{app_dir}/compose.yaml") or ""
        env = parse_env_file(await self._read(f"{app_dir}/.env") or "")
        allowed = await self._async_allowed_access(app.key)
        found = await self.hass.async_add_executor_job(
            self._variants_access, compose, env, app.key
        )
        return {
            service: {
                name: [a for a in access if a not in allowed]
                for name, access in group.items()
            }
            for service, group in found.items()
        }

    def _variants_access(
        self, compose: str, env: dict[str, str], app_key: str
    ) -> dict[str, dict[str, list[str]]]:
        """The host access each variant adds to the rest of the app."""
        definition = parse_definition(safe_load(compose))
        if not definition.groups:
            return {}

        every = stopped_variants(definition, set())
        rest = set(self._access(compose, env, app_key, every))
        return {
            service: {
                name: sorted(
                    set(self._access(compose, env, app_key, every - {member})) - rest
                )
                for name, member in group.items()
            }
            for service, group in definition.groups.items()
        }

    async def _async_service_values(
        self, app: AppInfo, wanted: dict[str, bool], values: dict[str, str]
    ) -> None:
        settings = self.get(app.key)
        if not settings.store:
            return

        turned_on = {name for name, on in wanted.items() if on}
        variables = [
            v
            for v in await self._async_store_variables(app.key)
            if v.services is not None and v.asked(turned_on)
        ]
        known = dict(settings.store.get("values") or {})
        given = {v.key: str(values[v.key]) for v in variables if v.key in values}
        if missing := [
            v.label or v.key
            for v in variables
            if v.required
            and v.type not in ("random", "boolean")
            and not str(given.get(v.key) or known.get(v.key) or v.default or "").strip()
        ]:
            raise AppError(f"{app.name} needs a value for: {', '.join(missing)}")

        if not given:
            return

        try:
            check_env(given)
        except ValueError as err:
            raise AppError(str(err)) from err

        env_path = f"{app.working_dir}/.env"
        await self._write(env_path, set_env_values(await self._read(env_path), given))
        settings.store["values"] = {**known, **given}
        await self.async_save()

    # --- jobs ---

    async def async_run_job(
        self,
        app_key: str,
        service: str,
        data: DockerData,
        timeout: int | None = None,
    ) -> dict:
        """Run a job now and wait for it: until it stops (mode exit, at most
        `timeout`), or for `run_for` (mode duration). The apps it requires are
        started for the run, and those this run started are stopped after it.
        AppError when it fails; the result says how it went."""
        app = data.apps.get(app_key)
        if app is None:
            raise AppError(f"app {app_key} not found")

        model = await self.async_load_model(app)
        job = model.definition.jobs.get(service)
        if job is None:
            raise AppError(f"{app_key} has no job {service}")

        if service not in model.services:
            raise AppError(f"{service} of {app_key} is turned off")

        if (app_key, service) in self.running_jobs:
            raise AppError(f"{service} of {app_key} is running already")

        self.check_alone(app_key)
        self.running_jobs.add((app_key, service))
        self._notify()
        started_apps: list[str] = []
        begin = datetime.now(UTC)
        try:
            for name in job.requires:
                target = self.find_app(name, data)
                if target is None:
                    raise AppError(f"{service} requires {name}, which is not installed")

                if not await self._async_app_ready(target, False, data):
                    await self._async_start_app(target, data)
                    started_apps.append(target)

                await self._async_wait_app(app_key, target, Requirement(app=name), data)

            container_id = await self._async_start_job(model, service)
            result = await self._async_watch_job(container_id, job, timeout)
        except (ComposeError, DockerError) as err:
            result = {"ok": False, "error": str(err)}
        finally:
            for target in reversed(started_apps):
                try:
                    await self.async_app_action(
                        target, await self.client.async_fetch(), "stop"
                    )
                except (AppError, DockerError) as err:
                    _LOGGER.warning("%s didn't stop after the job: %s", target, err)

            self.running_jobs.discard((app_key, service))
            self._notify()

        result = {
            "app": app_key,
            "service": service,
            "started": begin.isoformat(),
            "duration": round((datetime.now(UTC) - begin).total_seconds(), 1),
            **result,
        }
        if not result["ok"]:
            raise JobError(f"{service} of {app_key} failed: {result['error']}", result)

        return result

    async def _async_start_job(self, model: ComposeModel, service: str) -> str:
        """Start the job's container (made new when its config changed), with
        the services of its app it depends on."""
        await self.engine.async_up(model, services=[service])
        for raw in await self.engine.project_containers(model.project):
            if (raw.get("Labels") or {}).get(LABEL_SERVICE) == service:
                return raw["Id"]

        raise AppError(f"{service} has no container")

    async def _async_watch_job(
        self, container_id: str, job, timeout: int | None
    ) -> dict:
        loop = asyncio.get_running_loop()
        limit = job.run_for if job.mode == "duration" else timeout or job.timeout
        deadline = loop.time() + limit
        while True:
            state = (await self.client.async_container_inspect(container_id)).get(
                "State"
            ) or {}
            if not state.get("Running"):
                code = state.get("ExitCode")
                tail = await self._async_job_log(container_id)
                if code == 0:
                    return {"ok": True, "exit_code": 0, "log": tail}

                return {
                    "ok": False,
                    "exit_code": code,
                    "error": f"it stopped with code {code}",
                    "log": tail,
                }

            if loop.time() >= deadline:
                await self.engine.async_stop(container_id)
                tail = await self._async_job_log(container_id)
                if job.mode == "duration":
                    return {"ok": True, "exit_code": None, "log": tail}

                return {
                    "ok": False,
                    "exit_code": None,
                    "error": f"it ran longer than {limit} s and was stopped",
                    "log": tail,
                }

            await asyncio.sleep(2)

    async def _async_job_log(self, container_id: str) -> str:
        try:
            return await self.client.async_container_logs(container_id, tail=20)
        except DockerError:
            return ""

    async def async_set_schedule(self, app_key: str, service: str, state: str) -> None:
        """Remember the schedule of a job: wanted, made or off."""
        settings = self.settings.setdefault(app_key, AppSettings())
        if settings.schedules.get(service) == state:
            return

        settings.schedules[service] = state
        await self.async_save()
        self._notify()

    # --- store ---

    def installed_as(self, store_app: StoreApp, data: DockerData) -> str | None:
        """The app a store app is installed as, from any repository: one copy per app."""
        return next(
            (
                key
                for key, s in self.settings.items()
                if s.store and is_same_app(s.store, store_app) and key in data.apps
            ),
            None,
        )

    def store_paths(self, app_key: str) -> tuple[str, str]:
        return f"{self.apps_root}/{app_key}", f"{self.data_root}/{app_key}"

    async def async_move_repository(self, old_id: str, new_id: str) -> list[str]:
        """The store repository moved to another address: the apps installed from it
        are from the new one now (settings, backups and folder manifests), so they
        keep their updates. Returns the app keys that moved."""
        if old_id == new_id:
            return []

        moved = []
        for key, settings in self.settings.items():
            stores = [settings.store] + [h.get("store") for h in settings.history]
            changed = False
            for store in stores:
                if isinstance(store, dict) and store.get("repo_id") == old_id:
                    store["repo_id"] = new_id
                    changed = True

            if changed:
                moved.append(key)

        for key in moved:
            path = f"{self.store_paths(key)[0]}/{META_DIR}/manifest.json"
            try:
                text = await self._read(path)
                manifest = json.loads(text) if text else None
            except (AppError, OSError, ValueError) as err:
                _LOGGER.warning("Can't read the manifest of %s: %s", key, err)
                continue

            if isinstance(manifest, dict) and manifest.get("repo_id") == old_id:
                manifest["repo_id"] = new_id
                manifest["id"] = f"{new_id}.{manifest.get('app_id')}"
                await self._write(path, json.dumps(manifest, indent=2))

        if moved:
            await self.async_save()
            self._notify()

        return moved

    async def async_install_store_app(
        self,
        store_app: StoreApp,
        app_key: str | None = None,
        values: dict[str, str] | None = None,
        is_update: bool = False,
        data: DockerData | None = None,
        use_existing_data: bool = False,
        allow_host_access: bool = False,
        allowed_access: list[str] | None = None,
        services: dict[str, bool] | None = None,
        variants: dict[str, str] | None = None,
        schedules: list[str] | None = None,
        ignore_requirements: bool = False,
    ) -> str:
        """Install a store app, or install the new package of an installed one.

        `use_existing_data` takes a data folder that already has files (data moved
        from another server or CasaOS) instead of refusing it. Access to the host
        (Docker, host folders, privileged...) needs `allow_host_access`; for an
        update, only access the user hasn't allowed before. `allowed_access` is the
        access the user was shown: a package that asks for more (the store changed
        in the meantime) is refused. `variants` are the variants the user chose
        ({service: variant}); a service without one gets the one for the host's
        hardware, and an update keeps the one that runs.
        `schedules` are the jobs the user wants on their schedule; the others
        run only on demand until the user schedules them. A new app that lacks
        something it requires is refused; with `ignore_requirements` it is installed
        and starts without what is missing now.
        """
        if store_app.compose is None:
            raise AppError(f"{store_app.name} has no compose file")

        if app_key and not is_update and (problem := name_problem(app_key)):
            raise AppError(problem)

        app_key = safe_id(app_key or store_app.name)
        app_dir, data_dir = self.store_paths(app_key)
        self.local_path(app_dir)  # fail early when not mounted
        compose_path = f"{app_dir}/compose.yaml"
        override_path = f"{app_dir}/{OVERRIDE_FILE}"
        env_path = f"{app_dir}/.env"
        app = AppInfo(
            key=app_key,
            name=store_app.name,
            project=app_key,
            working_dir=app_dir,
            config_files=[compose_path, override_path],
        )

        # the app lock makes two installs of the same name wait for each other
        async with self._operation(app_key, "update" if is_update else "install"):
            installed = self.get(app_key).store
            if is_update and installed is None:
                raise AppError(f"{app_key} was not installed from a store")

            earlier = None  # values of an earlier install in the folder
            new_folders: list[str] = []  # removed again when the install fails
            if not is_update:
                if data is not None:
                    # as it is now: an install of the same name may have finished
                    # while this one waited for the lock
                    data = await self.client.async_fetch()

                if data and (other := self.installed_as(store_app, data)):
                    raise AppError(f"{store_app.name} is already installed as {other}")

                if app_key in data.apps if data else installed:
                    raise AppError(f"an app named {app_key} already exists")

                # settings of an app whose containers were removed outside are
                # stale; they are replaced only once the install worked
                installed = None
                earlier = await self._check_folder(
                    store_app, app_key, use_existing_data
                )
                new_folders = [app_dir] if earlier is None else []
                if not await self._async_exists(data_dir):
                    new_folders.append(data_dir)

            # the same in the rendered compose file: rendering keeps x-docker-apps
            definition = await self.hass.async_add_executor_job(
                lambda: parse_definition(safe_load(store_app.compose))
            )
            # values chosen at install time (a web port, secrets) stay on updates,
            # and on a reinstall into the folder of an earlier install. Home
            # Assistant's broker is read again each time, so a changed broker
            # password reaches the app; what the user sets now wins
            values = {
                **((installed or {}).get("values") or {}),
                **(earlier or {}),
                **mqtt_values(self.hass, definition.mqtt),
                **(values or {}),
            }
            check_choices(definition, services or {}, variants)
            # a broken override would stop the update halfway: refused before any change
            override = await self.hass.async_add_executor_job(
                parse_override, await self._read(override_path), override_path
            )
            variant_plan = await self._async_variant_plan(
                store_app,
                definition,
                override,
                await self._async_installed_services(compose_path)
                if is_update
                else set(),
                services,
                variants,
            )
            # the optional services on after the install: a variable of one that
            # is off is not asked
            on = {
                name
                for name, enabled in {
                    **{n: True for n in definition.services},
                    **default_choices(definition),
                    **(services or {}),
                    **variant_plan,
                }.items()
                if enabled
            }
            if not is_update and (
                missing := [
                    v.label or v.key
                    for v in store_app.variables
                    if v.required
                    and v.asked(on)
                    and v.type not in ("random", "boolean")
                    and not str(values.get(v.key) or v.default or "").strip()
                ]
            ):
                # the install dialog asks for them; an action may leave them out
                raise AppError(
                    f"{store_app.name} needs a value for: {', '.join(missing)}"
                )

            # apps installed before fixed container names were renamed keep them
            rename = installed.get("renamed_containers", False) if installed else True
            # and CasaOS apps installed before keep their data folder
            own = installed.get("own_data_folder", False) if installed else True

            def prepare() -> tuple[
                str, dict[str, str], list[str], set[int], set[str], dict
            ]:
                # rendering and parsing YAML take a while: not in the loop
                compose, env = self._render(store_app, app_key, values, rename, own)
                try:
                    check_env(env)  # before anything is written
                except ValueError as err:
                    raise AppError(f"{store_app.name}: {err}") from err

                access = self._access(
                    compose, env, app_key, {n for n, o in variant_plan.items() if not o}
                )
                rendered = interpolate(compose, env)
                return (
                    compose,
                    env,
                    access,
                    published_ports(rendered),
                    set(parse_services(compose)),
                    safe_load(rendered) or {},
                )

            (
                compose,
                env,
                access,
                wanted,
                package_services,
                rendered,
            ) = await self.hass.async_add_executor_job(prepare)
            if is_update:
                allowed = await self._async_allowed_access(app_key)
                new_access = [a for a in access if a not in allowed]
            else:
                new_access = access

            if new_access and not (
                allow_host_access
                and (allowed_access is None or set(new_access) <= set(allowed_access))
            ):
                raise HostAccessError(store_app.name, new_access, update=is_update)

            if (
                data is not None
                and not is_update
                and (
                    conflicts := await self._async_ports_in_use(
                        wanted, published_host_ports(data)
                    )
                )
            ):
                raise AppError(
                    f"ports already in use: {', '.join(map(str, sorted(conflicts)))}. "
                    "Choose another port."
                )

            # a container outside the app with one of its fixed names (a test
            # container, an earlier install) would stop it halfway: refused first
            if conflicts := container_name_conflicts(
                fixed_container_names(
                    rendered, override, {**(services or {}), **variant_plan}
                ),
                app_key,
                data or await self.client.async_fetch(),
            ):
                raise AppError(
                    f"container names already in use: {'; '.join(conflicts)}. "
                    "Remove or rename those containers first."
                )

            # also refused first: not after the images are pulled
            ignored = (
                None
                if is_update
                else await self._async_unmet(store_app, app_key, ignore_requirements)
            )

            backup = None
            started: list[str] = []
            failure: UpdateKeptError | None = None
            if installed:
                backup = await self._async_backup(
                    app,
                    [compose_path, env_path],
                    installed.get("version"),
                    dict(installed),
                )
            else:
                self.installing[app_key] = store_app.id

            # the update adds to it (new optional services, MQTT): put back on undo
            original_override = await self._read(override_path) if backup else None
            # services of the installed package: their state is the user's
            installed_services = (
                await self._async_installed_services(compose_path)
                if is_update
                else set()
            )
            try:
                # first, so a folder left by a crash is known as ours
                await self._write(
                    f"{app_dir}/{META_DIR}/manifest.json",
                    json.dumps(store_app.as_dict(with_compose=False), indent=2),
                )
                await self._write(compose_path, compose)
                await self._write(env_path, format_env(env))
                await self._async_write_data_files(store_app, app_key, env)
                if await self._read(override_path) is None:
                    await self._write(
                        override_path, f"{OVERRIDE_HEADER}services: {{}}\n"
                    )
                elif is_update:
                    await self._async_drop_gone_services(
                        app_key, override_path, package_services
                    )

                await self._async_store_choices(
                    override_path,
                    definition,
                    services,
                    is_update,
                    installed_services,
                    variant_plan,
                )
                await self._async_connect_mqtt(
                    override_path, definition, store_app.main_service
                )
                model = await self.async_load_model(app)
                await self._async_make_data_folders(model, app_key)
                await self._async_apply(
                    app_key,
                    model,
                    data,
                    pull=True,
                    started=started,
                    backup=backup,
                    ignore=ignored,
                )
                # a new package that doesn't come up healthy is rolled back
                if is_update and not self.self_service(data, app_key):
                    await self._async_wait_healthy(model.project, started)
            except (AppError, ComposeError, DockerError, OSError) as err:
                if backup is None:
                    # a failed first install leaves nothing behind, so it can be
                    # retried; a reinstall keeps the folders that were there
                    await self._async_discard_install(app_key, new_folders)
                    raise

                # an app that keeps no data can always go back
                if not (started and await self._async_keeps_data(app_key, started)):
                    if original_override is not None:
                        await self._write(override_path, original_override)

                    raise await self._async_undo_update(app, backup, data, err) from err

                # the new package stays and is recorded as installed
                failure = update_kept(store_app.name, err)
            finally:
                self.installing.pop(app_key, None)

            if not is_update:
                # the backups of an earlier install stay when its folder was used
                # again; with a new folder they point to files that are gone
                stale = self.settings.pop(app_key, None)
                self.settings[app_key] = AppSettings(
                    history=stale.history if stale and earlier is not None else []
                )

            settings = self.settings.setdefault(app_key, AppSettings())
            settings.managed = True
            if ignored is not None:
                settings.ignored_requirements = ignored

            settings.store = {
                "repo_id": store_app.repo_id,
                "app_id": store_app.app_id,
                "name": store_app.name,
                "icon": store_app.icon,
                "version": store_app.version or store_app.package_version,
                "package_version": store_app.package_version,
                # the package version is a revision: compared as a number
                "revision": store_app.has_revision,
                "content_hash": store_app.content_hash,
                "values": {v.key: env[v.key] for v in store_app.variables} | values,
                "main_service": store_app.main_service,
                "web_port": values.get("APP_PORT") or store_app.web_port,
                "web_path": store_app.web_path,
                "web_target": store_app.web_target,
                "web_scheme": store_app.web_scheme,
                "renamed_containers": rename,
                "own_data_folder": own,
                "access": access,  # allowed by the user
            }
            # a store app's jobs run on a schedule only when the user says so;
            # a job new in an update waits for the user too
            for job in definition.jobs:
                if job not in settings.schedules:
                    settings.schedules[job] = (
                        SCHEDULE_WANTED if job in (schedules or []) else SCHEDULE_OFF
                    )

            await self.async_save()

        if failure:
            raise failure

        return app_key

    async def _async_write_data_files(
        self, store_app: StoreApp, app_key: str, env: dict[str, str]
    ) -> None:
        """Files the app needs in its data folder (a default config). A file that is
        there already is the user's, from an earlier install or edit: it stays."""
        files = render_files(store_app, env)
        if not files:
            return

        local = self.local_path(f"{self.store_paths(app_key)[1]}/data")
        secrets = [
            env[v.key]
            for v in store_app.variables
            if v.type in ("random", "password") and env.get(v.key)
        ]

        def write() -> None:
            data_dir = os.path.realpath(local)  # reads the disk: not in the loop
            for path, text in files.items():
                target = os.path.realpath(os.path.join(data_dir, path))
                if not target.startswith(data_dir + os.sep) or os.path.exists(target):
                    continue  # outside the data folder, or the user's file

                folders, folder = [], os.path.dirname(target)
                while not os.path.exists(folder):
                    folders.append(folder)
                    folder = os.path.dirname(folder)

                # a script (#!) is executable, as in the store's repository: an
                # app may run it as its command (Mosquitto's dynsec-setup.sh).
                # The archive gives the text only, not the file mode.
                script = text.startswith("#!")
                if any(secret in text for secret in secrets):
                    # a password in it: the owner's (the app's PUID)
                    write_text(target, text, private=True, owner=self.owner)
                    if script:
                        os.chmod(target, os.stat(target).st_mode | 0o110)
                else:
                    write_text(target, text)
                    # writable for the user the app runs as, as Runtipi does:
                    # apps change their config files and create files here
                    os.chmod(target, 0o777 if script else 0o666)

                for folder in folders:
                    os.chmod(folder, 0o777)

        await self.hass.async_add_executor_job(write)

    async def _async_make_data_folders(self, model: ComposeModel, app_key: str) -> None:
        """The folders a store app mounts from its data folder, made before it
        starts. Docker would make the missing ones root's, and an app that runs as
        another user (PUID 1000, node-red) then can't write its data.
        They belong to the owner and are open to the user the app runs as (0777,
        as Runtipi does); folders that are there stay as they are."""
        data_dir = posixpath.normpath(self.store_paths(app_key)[1])
        sources = {data_dir}
        for service in model.services.values():
            for volume in service.get("volumes") or []:
                entry = mount_entry(volume, model)
                # a path in the data folder (a named volume never is)
                if entry and entry["source"]:
                    source = posixpath.normpath(entry["source"])
                    if source.startswith(f"{data_dir}/"):
                        sources.add(source)

        local_root = self.local_path(data_dir)
        folders = {self.local_path(s): s == data_dir for s in sources}
        owner = self.owner

        def make() -> None:
            root = os.path.realpath(local_root)
            for folder, is_root in sorted(folders.items()):
                missing = []
                while not os.path.lexists(folder):
                    missing.append(folder)
                    folder = os.path.dirname(folder)

                real = os.path.realpath(folder)
                if not is_root and real != root and not real.startswith(root + os.sep):
                    continue  # a link out of the data folder

                for path in reversed(missing):
                    os.makedirs(path, exist_ok=True)
                    set_owner(path, owner)
                    os.chmod(path, 0o775 if is_root or path == local_root else 0o777)

        await self.hass.async_add_executor_job(make)

    def _render(
        self,
        store_app: StoreApp,
        app_key: str,
        values: dict[str, str],
        rename_containers: bool = True,
        own_data_folder: bool = True,
    ) -> tuple[str, dict[str, str]]:
        return render_app(
            store_app,
            app_key,
            self.store_paths(app_key)[1],
            self.data_root,
            values,
            {
                "TZ": str(self.hass.config.time_zone or "UTC"),
                "PUID": str(self.owner[0] if self.owner else 1000),
                "PGID": str(self.owner[1] if self.owner else 1000),
            },
            rename_containers,
            own_data_folder,
        )

    async def _async_installed_services(self, path: str) -> set[str]:
        """The services of the installed package."""
        return set(
            await self.hass.async_add_executor_job(
                parse_services, await self._read(path) or ""
            )
        )

    async def _async_variant_plan(
        self,
        store_app: StoreApp,
        definition: AppDefinition,
        override: dict,
        installed: set[str],
        services: dict[str, bool] | None = None,
        variants: dict[str, str] | None = None,
    ) -> dict[str, bool]:
        """Which services of the variant groups run after an install or an update.
        `installed` are the services of the installed package: their groups stay as
        they are, the others are set up as on install."""
        if not definition.groups:
            return {}

        compose = await self.hass.async_add_executor_job(safe_load, store_app.compose)
        plan = kept_variants(definition, compose, override, installed)
        if definition.groups.keys() <= installed:
            return plan

        on = {**default_choices(definition), **(services or {})}
        facts = await self.async_facts(definition)
        return chosen_variants(definition, on, variants or {}, facts) | plan

    def _access(
        self,
        compose: str,
        env: dict[str, str],
        app_key: str,
        stopped: set[str] | None = None,
    ) -> list[str]:
        """The host access of a rendered store app, without the `stopped` services;
        AppError for files it would read outside its folder."""
        app_dir = self.store_paths(app_key)[0]
        try:
            rendered = safe_load(interpolate(compose, env)) or {}
            check_store_files(rendered, app_dir)
        except (ComposeError, yaml.YAMLError, ValueError) as err:
            raise AppError(f"{app_key}: {err}") from err

        for name in stopped or ():
            rendered["services"].pop(name, None)

        return host_access(rendered, app_dir, self.data_root)

    def _allowed_access(self, app_key: str, store: dict) -> list[str]:
        """The access the user allowed for an installed store app; for one from
        before this was asked, what its installed files have. Reads files: not
        in the loop."""
        if store.get("access") is not None:
            return list(store["access"])

        app_dir = self.store_paths(app_key)[0]
        compose = read_text(self.local_path(f"{app_dir}/compose.yaml")) or ""
        env = parse_env_file(read_text(self.local_path(f"{app_dir}/.env")) or "")
        try:
            return self._access(compose, env, app_key)
        except AppError:
            return []

    async def _async_allowed_access(self, app_key: str) -> list[str]:
        store = dict(self.get(app_key).store or {})
        return await self.hass.async_add_executor_job(
            self._allowed_access, app_key, store
        )

    async def async_new_access(self, app_key: str, store_app: StoreApp) -> list[str]:
        """Access the new package of an installed store app asks for beyond what
        was allowed. Rendering and parsing take a while: not in the loop."""
        store = dict(self.get(app_key).store or {})
        app_dir = self.store_paths(app_key)[0]
        path = f"{app_dir}/{OVERRIDE_FILE}"
        definition = await self.hass.async_add_executor_job(
            lambda: parse_definition(safe_load(store_app.compose))
        )
        plan = {}
        if definition.groups:
            plan = await self._async_variant_plan(
                store_app,
                definition,
                parse_override(await self._read(path), path),
                await self._async_installed_services(f"{app_dir}/compose.yaml"),
            )

        stopped = {name for name, on in plan.items() if not on}

        def new_access() -> list[str]:
            compose, env = self._render(
                store_app,
                app_key,
                dict(store.get("values") or {}),
                store.get("renamed_containers", False),
                store.get("own_data_folder", False),
            )
            allowed = self._allowed_access(app_key, store)
            access = self._access(compose, env, app_key, stopped)
            return [a for a in access if a not in allowed]

        return await self.hass.async_add_executor_job(new_access)

    async def async_allow_access(
        self, app_key: str, store_app: StoreApp, shown: list[str] | None = None
    ) -> None:
        """Allow the access of the new package, so the update can go ahead.
        `shown` is the access the user saw: one that asks for more is refused."""
        settings = self.get(app_key)
        if not settings.store:
            raise AppError(f"{app_key} was not installed from a store")

        new = await self.async_new_access(app_key, store_app)
        if shown is not None and (more := [a for a in new if a not in shown]):
            raise HostAccessError(store_app.name, more, update=True)

        allowed = await self._async_allowed_access(app_key)
        settings.store["access"] = sorted({*allowed, *new})
        await self.async_save()
        self._notify()

    async def _async_ports_in_use(
        self, ports: set[int], published: set[int]
    ) -> set[int]:
        """The ports that containers publish, or that the host already listens on."""
        busy = ports & published
        if self.host_network:
            busy |= await self.hass.async_add_executor_job(
                host_ports_in_use, ports - published
            )

        return busy

    async def async_check_ports(
        self,
        store_app: StoreApp,
        data: DockerData,
        web_port: int | None = None,
        name: str | None = None,
    ) -> dict:
        """Ports and name of a store app before installing: which ports are taken,
        a free web port, and whether the name is taken or an earlier install.

        The web port can be changed in the install dialog; other ports are fixed in
        the compose file, so a taken one blocks the install.
        """
        if store_app.compose is None:
            return {"busy": [], "web_port": None}

        key = safe_id(name or store_app.name)
        name_error, earlier, existing_data = None, None, None
        if other := self.installed_as(store_app, data):
            name_error = f"{store_app.name} is already installed as {other}."
        elif name and (problem := name_problem(name)):
            name_error = problem
        elif key in data.apps:
            name_error = f"An app named {key} already exists. Choose another name."
        else:
            try:
                earlier = await self._check_folder(store_app, key)
            except ExistingDataError as err:
                existing_data = err.folder  # the user decides in the dialog
            except AppError as err:
                name_error = str(err)

        # a reinstall offers the web port of the earlier install
        earlier_port = (earlier or {}).get("APP_PORT", "")
        web = (
            web_port
            or (int(earlier_port) if earlier_port.isdigit() else None)
            or store_app.web_port
        )
        values = {"APP_PORT": str(web)} if web else {}

        def prepare() -> tuple[list[str], dict, str | None, set[int], dict[str, str]]:
            # rendering and parsing YAML take a while: not in the loop
            compose, env = self._render(store_app, key, values)
            try:
                every = stopped_variants(parse_definition(safe_load(compose)), set())
                access = self._access(compose, env, key, every)
                variants, error = self._variants_access(compose, env, key), None
            except AppError as err:
                access, variants, error = [], {}, str(err)

            rendered = interpolate(compose, env)
            names = fixed_container_names(safe_load(rendered) or {}, {})
            return access, variants, error, published_ports(rendered), names

        (
            access,
            variants_access,
            error,
            wanted,
            names,
        ) = await self.hass.async_add_executor_job(prepare)
        name_error = name_error or error
        # as the install refuses them, but before the user fills in the dialog
        if not name_error and (taken := container_name_conflicts(names, key, data)):
            name_error = (
                f"Container names already in use: {'; '.join(taken)}. "
                "Remove or rename those containers first."
            )

        published = published_host_ports(data)
        busy = await self._async_ports_in_use(wanted, published)
        free = web
        if web and web in busy:
            taken = (wanted - {web}) | published
            candidates = [
                port
                for port in range(web + 1, min(web + 200, 65536))
                if port not in taken
            ]
            if self.host_network:
                free = await self.hass.async_add_executor_job(
                    first_free_port, candidates
                )
            elif candidates:
                free = candidates[0]

            free = free or web

        return {
            "busy": sorted(busy - {web} if free != web else busy),
            "web_port": free,
            "web_port_taken": bool(web and web in busy),
            "requested_web_port": web,
            "name_error": name_error,
            "existing_data": existing_data,
            "reinstall": earlier is not None,
            "access": access,  # to allow in the dialog
            # what each variant of a service adds to it
            "variants_access": variants_access,
            # every host port the app opens, the web port too
            "ports": sorted(wanted),
            # the dialog shows these instead of the store defaults; generated
            # secrets are not asked, so they don't leave the server
            "values": {
                v.key: earlier[v.key]
                for v in store_app.variables
                if earlier and v.type != "random" and v.key in earlier
            },
        }

    def _root_folder(self, folder: str) -> str | None:
        """Which root folder this app or data folder is or holds: never used for one
        app, as removing its data would remove every app's."""
        path = posixpath.normpath(folder)
        for root, what in ((self.apps_root, "apps"), (self.data_root, "data")):
            root = posixpath.normpath(root)
            if path == "/" or path == root or root.startswith(f"{path}/"):
                return f"The folder `{folder}` is or holds the {what} folder"

        return None

    async def _check_folder(
        self, store_app: StoreApp, app_key: str, use_existing_data: bool = False
    ) -> dict[str, str] | None:
        """Whether a store app can go into its folders: None when they are missing
        or empty. An app folder with the manifest of the same store app is an earlier
        install (removed keeping its files, pruned, or copied from another server):
        its values (passwords, web port) are returned to be kept, and its data folder
        is used again. Any other folder belongs to someone else and is never written:
        AppError, also for a data folder with files next to a new app folder.
        """
        app_dir, data_dir = self.store_paths(app_key)
        for folder in (app_dir, data_dir):
            if problem := self._root_folder(folder):
                raise AppError(f"{problem}. Choose another name.")

        local = self.local_path(app_dir)
        data_local = self.paths.to_local(data_dir)  # not mounted: nothing to check

        def empty(path: str) -> bool:
            return not os.path.exists(path) or (
                os.path.isdir(path) and not os.listdir(path)
            )

        def check() -> dict[str, str] | None:
            if empty(local):
                if data_local and not empty(data_local) and not use_existing_data:
                    raise ExistingDataError(data_dir)

                return None

            try:
                owner = json.loads(read_text(f"{local}/{META_DIR}/manifest.json") or "")
            except (ValueError, OSError):  # OSError: the path is a file
                owner = {}

            if not isinstance(owner, dict) or not owner.get("app_id"):
                problem = "has files that were not installed from an app store"
            elif not is_same_app(owner, store_app):
                problem = f"holds another app, `{owner.get('name') or owner['app_id']}`"
            elif owner.get("repo_id") != store_app.repo_id:
                problem = (
                    f"holds `{owner.get('name') or owner['app_id']}` "
                    f"from another repository, `{owner.get('repo_id')}`"
                )
            else:
                env = parse_env_file(read_text(f"{local}/.env") or "")
                keys = {v.key for v in store_app.variables} | {"APP_PORT"}
                return {k: v for k, v in env.items() if k in keys}

            raise AppError(f"The folder `{app_dir}` {problem}. Choose another name.")

        return await self.hass.async_add_executor_job(check)

    async def _async_exists(self, host_path: str) -> bool:
        """Whether a folder exists; an unmounted one counts as existing (not ours)."""
        local = self.paths.to_local(host_path)
        return local is None or await self.hass.async_add_executor_job(
            os.path.exists, local
        )

    async def _async_discard_install(self, app_key: str, folders: list[str]) -> None:
        """Remove the containers, networks and new folders of a failed install."""
        try:
            await self.engine.async_down(app_key)
            for folder in folders:
                await self.hass.async_add_executor_job(
                    remove_tree, self.local_path(folder)
                )
        except (AppError, DockerError, OSError) as err:
            _LOGGER.warning("Clean-up after the failed install of %s: %s", app_key, err)

    async def async_uninstall(
        self, app: AppInfo, data: DockerData, remove_data: bool = False
    ) -> None:
        if self.self_service(data, app.key):
            raise AppError("Home Assistant can't remove its own app")

        remove_data = remove_data and bool(self.get(app.key).store)
        folders = []
        for folder in self.store_paths(app.key) if remove_data else ():
            if problem := self._root_folder(folder):
                # an install from before this check: the root stays
                _LOGGER.warning("%s; it is not removed with %s", problem, app.key)
                continue

            # check first, so nothing is removed when the data can't be deleted
            folders.append(self.local_path(folder))

        async with self._operation(app.key, "uninstall"):
            if app.is_compose:
                # by the project label: works when the compose files were deleted
                await self.engine.async_down(app.project, remove_data)
            else:
                for container in data.app_containers(app.key):
                    await self.engine.async_remove(container.id, remove_data)

            for folder in folders:
                await self.hass.async_add_executor_job(remove_tree, folder)

            self.settings.pop(app.key, None)
            await self.async_save()
