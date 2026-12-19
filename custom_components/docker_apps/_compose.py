"""A small compose engine in Python, on top of the Docker Engine API.

It reads compose files and `.env`, then creates networks, volumes and containers with
the standard `com.docker.compose.*` labels, so `docker compose`, Arcane, Dockge and
Portainer still see the same projects. Covered: the common Compose spec subset
(image, ports, volumes, devices, networks, network_mode, healthcheck, depends_on with
conditions, env_file, profiles, extends, deploy resources, gpus, restart, logging,
secrets and configs from files, ...). Not covered: `build`, `include`, swarm-only
keys; a service with a key it can't apply is refused instead of changed silently.
"""

# cspell:words Blkio cgroupns cpuset Dockge IOps kmgt memswap nocopy Pids pstart
# cspell:words Realtime Rootfs swappiness Sysctls Ulimits Userns

from __future__ import annotations

import asyncio
import hashlib
import json
import posixpath
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field

import yaml

from ._definition import AppDefinition, parse_definition
from ._docker_client import DockerClient, DockerError
from ._models import (
    LABEL_CONFIG_FILES,
    LABEL_NUMBER,
    LABEL_ONEOFF,
    LABEL_PROJECT,
    LABEL_SERVICE,
    LABEL_WORKING_DIR,
    NEW_SUFFIX,
    OLD_SUFFIX,
)
from ._yaml import GuardedLoader
from .const import _LOGGER

LABEL_CONFIG_HASH = "com.docker.compose.config-hash"
LABEL_ENV_FILE = "com.docker.compose.project.environment_file"
LABEL_VERSION = "com.docker.compose.version"
LABEL_NETWORK = "com.docker.compose.network"
LABEL_VOLUME = "com.docker.compose.volume"
LABEL_DEPENDS_ON = "com.docker.compose.depends_on"
ENGINE_VERSION = "docker-apps"
# Docker names anonymous volumes with 64 hex characters
ANONYMOUS = re.compile(r"[0-9a-f]{64}")
HEALTH_TIMEOUT = 600
SYSTEMPATHS_UNCONFINED = "systempaths=unconfined"

# service keys the engine applies; others are refused, not dropped
SUPPORTED_KEYS = frozenset(
    [
        "blkio_config",
        "cap_add",
        "cap_drop",
        "cgroup",
        "cgroup_parent",
        "command",
        "container_name",
        "configs",
        "cpu_period",
        "cpu_quota",
        "cpu_rt_period",
        "cpu_rt_runtime",
        "cpu_shares",
        "cpus",
        "cpuset",
        "depends_on",
        "deploy",
        "device_cgroup_rules",
        "devices",
        "dns",
        "dns_opt",
        "dns_search",
        "domainname",
        "entrypoint",
        "env_file",
        "environment",
        "expose",
        "extends",
        "extra_hosts",
        "gpus",
        "group_add",
        "healthcheck",
        "hostname",
        "image",
        "init",
        "ipc",
        "labels",
        "logging",
        "mac_address",
        "mem_limit",
        "mem_reservation",
        "mem_swappiness",
        "memswap_limit",
        "network_mode",
        "networks",
        "oom_kill_disable",
        "oom_score_adj",
        "pid",
        "pids_limit",
        "ports",
        "privileged",
        "profiles",
        "pull_policy",
        "read_only",
        "restart",
        "runtime",
        "scale",
        "secrets",
        "security_opt",
        "shm_size",
        "stdin_open",
        "stop_grace_period",
        "stop_signal",
        "storage_opt",
        "sysctls",
        "tmpfs",
        "tty",
        "ulimits",
        "user",
        "userns_mode",
        "uts",
        "volumes",
        "volumes_from",
        "working_dir",
    ]
)
# keys with no effect for a single Linux container here (`build`: the image is used)
IGNORED_KEYS = frozenset(
    [
        "annotations",
        "attach",
        "build",
        "cpu_count",
        "cpu_percent",
        "credential_spec",
        "develop",
        "isolation",
        "platform",
    ]
)

# $$, the start of ${...} and $NAME; or the end of a ${...}
_VAR = re.compile(
    r"\$(?:(?P<escaped>\$)|(?P<open>\{)|(?P<named>[A-Za-z_][A-Za-z0-9_]*))|\}"
)
# variables inside the default of another one: more is no real compose file
MAX_NESTED = 20
# inside ${...}: a name, then an optional operator (:- - :? ? :+ +) and its argument
_BRACED = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])(.*))?", re.DOTALL)
_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ns|us|ms|s|m|h)")
_DURATION_NS = {"ns": 1, "us": 1e3, "ms": 1e6, "s": 1e9, "m": 60e9, "h": 3600e9}
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?$", re.IGNORECASE)
_SIZE_MUL = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


class ComposeError(Exception):
    """The compose project can't be read or applied."""


# --- reading ---


def parse_env_file(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("export "):
            line = line[7:].lstrip()

        key, sep, value = line.partition("=")
        if not sep:
            continue

        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = (
                value[1:-1]
                .replace('\\"', '"')
                .replace("\\\\", "\\")
                .replace("$$", "$")  # as docker compose reads it
            )
        elif len(value) >= 2 and value[0] == value[-1] == "'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()

        values[key.strip()] = value

    return values


def _braced_ends(text: str) -> dict[int, int]:
    """Where each ${...} ends: {position of its $: position of its }}. A default can
    hold other variables, so the first } is not always the one."""
    ends: dict[int, int] = {}
    open_: list[int] = []
    for match in _VAR.finditer(text):
        if match["open"]:
            open_.append(match.start())
        elif match[0] == "}" and open_:
            ends[open_.pop()] = match.start()

    return ends


def interpolate(value, env: dict[str, str], nested: int = 0):
    """Replace ${VAR}, ${VAR:-default}, ${VAR-default}, ${VAR:?err} and $VAR; the
    default and the error can hold variables too."""
    if isinstance(value, dict):
        return {k: interpolate(v, env) for k, v in value.items()}

    if isinstance(value, list):
        return [interpolate(v, env) for v in value]

    if not isinstance(value, str) or "$" not in value:
        return value

    if nested > MAX_NESTED:
        raise ComposeError("too many variables inside each other")

    def braced(text: str) -> str:
        parsed = _BRACED.fullmatch(text)
        if parsed is None:
            return env.get(text, "")

        name, op, arg = parsed.groups()
        current = env.get(name)
        if op is None:
            return current or ""

        unset = current is None or (op.startswith(":") and current == "")
        if op.endswith("-"):
            return interpolate(arg, env, nested + 1) if unset else current

        if op.endswith("?"):
            if unset:
                reason = interpolate(arg, env, nested + 1)
                raise ComposeError(f"variable {name} is required: {reason}")

            return current

        return "" if unset else interpolate(arg, env, nested + 1)

    ends = _braced_ends(value)
    result = []
    done = 0  # the text before it is in the result
    for match in _VAR.finditer(value):
        start, end = match.span()
        if start < done:
            continue  # inside the variable before it

        if match["open"]:
            close = ends.get(start, end)
            if close == end:
                continue  # empty, or without an end: no variable

            text, end = braced(value[end:close]), close + 1
        elif match["escaped"]:
            text = "$"
        elif match["named"]:
            text = env.get(match["named"], "")
        else:
            continue  # a } of its own

        result += [value[done:start], text]
        done = end

    return "".join([*result, value[done:]])


class Override:
    """`!override value`: replaces the value of earlier files instead of merging."""

    def __init__(self, value):
        self.value = value


class Reset:
    """`!reset`: removes the value of earlier files."""


class ComposeLoader(GuardedLoader):
    """YAML loader that knows the compose merge tags `!override` and `!reset`."""


def _construct_override(loader: yaml.SafeLoader, node: yaml.Node) -> Override:
    if isinstance(node, yaml.SequenceNode):
        return Override(loader.construct_sequence(node, deep=True))

    if isinstance(node, yaml.MappingNode):
        return Override(loader.construct_mapping(node, deep=True))

    return Override(loader.construct_scalar(node))


ComposeLoader.add_constructor("!override", _construct_override)
ComposeLoader.add_constructor("!reset", lambda loader, node: Reset())


class ComposeDumper(yaml.SafeDumper):
    """YAML dumper that writes `!override` values back."""


def _represent_override(dumper: yaml.SafeDumper, data: Override) -> yaml.Node:
    if isinstance(data.value, list):
        return dumper.represent_sequence("!override", data.value)

    if isinstance(data.value, dict):
        return dumper.represent_mapping("!override", data.value)

    return dumper.represent_scalar("!override", str(data.value))


ComposeDumper.add_representer(Override, _represent_override)
ComposeDumper.add_representer(
    Reset, lambda dumper, data: dumper.represent_scalar("!reset", "")
)


def load_yaml(text: str):
    return yaml.load(text, Loader=ComposeLoader)


def untag(value):
    """Resolve merge tags in a value that has nothing to merge with."""
    if isinstance(value, Override):
        return untag(value.value)

    if isinstance(value, dict):
        return {k: untag(v) for k, v in value.items() if not isinstance(v, Reset)}

    if isinstance(value, list):
        return [untag(v) for v in value]

    return value


def merge(base, override):
    """Merge compose files like `docker compose -f a -f b`."""
    if isinstance(base, dict) and isinstance(override, dict):
        result = dict(base)
        for key, value in override.items():
            if isinstance(value, Reset):
                result.pop(key, None)
            elif isinstance(value, Override):
                result[key] = untag(value.value)
            elif key not in result:
                result[key] = untag(value)
            elif key in (
                "ports",
                "expose",
                "dns",
                "dns_search",
                "tmpfs",
                "cap_add",
                "cap_drop",
                "group_add",
                "security_opt",
                "device_cgroup_rules",
                "dns_opt",
            ):
                result[key] = list(
                    dict.fromkeys([*_as_list(result[key]), *_as_list(value)])
                )
            elif key in ("volumes", "devices") and isinstance(value, list):
                result[key] = _merge_by_target(result[key], value)
            elif key in ("environment", "labels"):
                # a list (`- KEY=value`) and a map merge by key
                result[key] = {**as_mapping(result[key]), **as_mapping(value)}
            else:
                result[key] = merge(result[key], value)

        return result

    return override


def as_mapping(value) -> dict:
    """Compose environment or labels as a dict; `KEY` alone maps to None."""
    if isinstance(value, dict):
        return dict(value)

    result = {}
    for item in value or []:
        key, sep, val = str(item).partition("=")
        result[key] = val if sep else None

    return result


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def _merge_by_target(base: list, override: list) -> list:
    def target(item):
        return item.get("target") if isinstance(item, dict) else split_volume(item)[1]

    result = {target(i): i for i in base}
    result.update({target(i): i for i in override})
    return list(result.values())


@dataclass
class ComposeModel:
    project: str
    working_dir: str  # host path
    config_files: list[str]  # host paths
    env_file: str | None
    services: dict[str, dict]
    networks: dict[str, dict]
    volumes: dict[str, dict]
    secrets: dict[str, dict] = field(default_factory=dict)
    configs: dict[str, dict] = field(default_factory=dict)
    # services with a profile: not started here, and their containers (started with
    # `--profile`) are no orphans; name: spec
    inactive: dict[str, dict] = field(default_factory=dict)
    # x-docker-apps of the merged compose files (override included)
    definition: AppDefinition = field(default_factory=AppDefinition)

    def resolve(self, path: str) -> str:
        """Resolve a host path relative to the project folder."""
        return posixpath.normpath(posixpath.join(self.working_dir, path))


def load_model(
    project: str,
    working_dir: str,
    files: dict[str, str],
    env_text: str | None,
    env_file: str | None = None,
    read_file: Callable[[str], str | None] | None = None,
) -> ComposeModel:
    """Build the model from compose file contents (keyed by host path)."""
    env = parse_env_file(env_text) if env_text else {}
    data: dict = {}
    for name, text in files.items():
        try:
            loaded = load_yaml(text) or {}
        except yaml.YAMLError as err:
            # PyYAML calls the text "<unicode string>": name the file instead
            detail = str(err).replace('"<unicode string>"', posixpath.basename(name))
            raise ComposeError(f"{name} is not valid YAML: {detail}") from err

        if not isinstance(loaded, dict):
            raise ComposeError(f"{name} is not a compose file")

        if "include" in loaded:
            raise ComposeError(f"'include' is not supported ({name})")

        # each file on its own, as docker compose does: a service must not take over
        # what another file (the override) says about the service it extends
        data = merge(data, _extended(loaded, data, working_dir, read_file))

    data = untag(data)
    data.setdefault("services", {})
    data = interpolate(data, env)
    definition = parse_definition(data)
    project = data.get("name") or project
    services = {}
    inactive = {}
    for name, service in (data.get("services") or {}).items():
        service = dict(service or {})
        if service.get("profiles"):
            inactive[name] = service  # profiles are opt-in and none is active
            continue

        if not service.get("image"):
            raise ComposeError(
                f"service '{name}' has no image ('build' is not supported)"
            )

        services[name] = service

    _use_variants(services, inactive, definition)
    model = ComposeModel(
        project=project,
        working_dir=working_dir,
        config_files=list(files),
        env_file=env_file,
        services=services,
        networks={k: v or {} for k, v in (data.get("networks") or {}).items()},
        volumes={k: v or {} for k, v in (data.get("volumes") or {}).items()},
        secrets={k: v or {} for k, v in (data.get("secrets") or {}).items()},
        configs={k: v or {} for k, v in (data.get("configs") or {}).items()},
        inactive=inactive,
        definition=definition,
    )

    if read_file is not None:
        for service in services.values():
            service["_env_file_values"] = _read_env_files(model, service, read_file)

    return model


def _extend(
    name: str,
    services: dict,
    directory: str,
    read_file: Callable[[str], str | None] | None,
    files: dict[str, dict],
    chain: tuple,
) -> dict:
    """The service with what it `extends` merged in, from this or another file.

    `files` caches the services of other files by host path; `chain` finds loops.
    """
    service = dict(services[name] or {})
    spec = service.pop("extends", None)
    if not spec:
        return service

    if isinstance(spec, str):
        spec = {"service": spec}

    base = spec.get("service")
    source, base_directory = services, directory
    if file := spec.get("file"):
        path = posixpath.normpath(posixpath.join(directory, file))
        if path not in files:
            text = read_file(path) if read_file else None
            if text is None:
                raise ComposeError(f"service '{name}': extends file {file} not found")

            loaded = untag(load_yaml(text) or {})
            files[path] = (
                loaded.get("services") if isinstance(loaded, dict) else None
            ) or {}

        source, base_directory = files[path], posixpath.dirname(path)

    if base not in source:
        raise ComposeError(f"service '{name}': extends unknown service '{base}'")

    key = (id(source), base)
    if key in chain:
        raise ComposeError(f"service '{name}': extends loops at '{base}'")

    parent = _extend(base, source, base_directory, read_file, files, (*chain, key))
    return merge(parent, service)


def _extended(
    loaded: dict,
    earlier: dict,
    directory: str,
    read_file: Callable[[str], str | None] | None,
) -> dict:
    """A compose file with the `extends` of its services merged in."""
    services = loaded.get("services")
    if not isinstance(services, dict) or not any(
        isinstance(s, dict) and s.get("extends") for s in services.values()
    ):
        return loaded

    # the override may extend a service of the file before it
    defined = {**(earlier.get("services") or {}), **services}
    files: dict[str, dict] = {}
    return {
        **loaded,
        "services": {
            name: _extend(
                name, defined, directory, read_file, files, ((id(defined), name),)
            )
            for name in services
        },
    }


def resolve_extends(data: dict) -> dict:
    """The compose file of a package with the `extends` within it merged in; one
    that names another file, or that can't be merged, is left as it is."""
    services = data.get("services")
    for spec in (services if isinstance(services, dict) else {}).values():
        extends = spec.get("extends") if isinstance(spec, dict) else None
        if isinstance(extends, dict) and extends.get("file"):
            return data

    try:
        return _extended(data, {}, "", None)
    except ComposeError:
        return data  # refused with its reason when it is installed


def _use_variants(
    services: dict[str, dict], inactive: dict[str, dict], definition: AppDefinition
) -> None:
    """A variant takes the place of the service it is for: the others wait for it
    and reach it by that service's name."""
    for base, group in definition.groups.items():
        member = next((s for s in group.values() if s != base and s in services), None)
        if member is None or base not in inactive:
            continue

        for spec in services.values():
            needed = spec.get("depends_on")
            if not needed or base not in needed or member in needed:
                continue

            spec["depends_on"] = (
                [member if n == base else n for n in needed]
                if isinstance(needed, list)
                else {(member if n == base else n): v for n, v in needed.items()}
            )

        spec = services[member]
        if spec.get("network_mode"):
            continue

        networks = spec.get("networks") or ["default"]
        if isinstance(networks, list):
            networks = dict.fromkeys(networks)

        spec["networks"] = {
            name: {
                **(own or {}),
                "aliases": list(dict.fromkeys([*(own or {}).get("aliases", []), base])),
            }
            for name, own in networks.items()
        }


def _read_env_files(model: ComposeModel, service: dict, read_file) -> dict[str, str]:
    values: dict[str, str] = {}
    entries = service.get("env_file") or []
    for entry in entries if isinstance(entries, list) else [entries]:
        path, required = (
            (entry, True)
            if isinstance(entry, str)
            else (
                entry.get("path"),
                entry.get("required", True),
            )
        )
        text = read_file(model.resolve(path))
        if text is None:
            if required:
                raise ComposeError(f"env_file {path} not found")

            continue

        values.update(parse_env_file(text))

    return values


# --- conversion to Docker API ---


def duration_ns(value) -> int | None:
    if value is None:
        return None

    if isinstance(value, (int, float)):
        return int(value * 1e9)

    total = sum(float(n) * _DURATION_NS[u] for n, u in _DURATION.findall(str(value)))
    return int(total)


def size_bytes(value) -> int | None:
    if value is None:
        return None

    if isinstance(value, (int, float)):
        return int(value)

    match = _SIZE.match(str(value).strip())
    if not match:
        raise ComposeError(f"invalid size '{value}'")

    return int(float(match[1]) * _SIZE_MUL[match[2].lower()])


def _split_command(value) -> list[str] | None:
    if value is None:
        return None

    if isinstance(value, list):
        return [str(v) for v in value]

    return shlex.split(str(value))


def _environment(service: dict) -> list[str]:
    values = dict(service.get("_env_file_values") or {})
    for key, value in as_mapping(service.get("environment")).items():
        if value is None:
            values.pop(key, None)
        elif isinstance(value, bool):
            values[key] = "true" if value else "false"
        else:
            values[key] = str(value)

    return [f"{k}={v}" for k, v in values.items()]


def _labels(value) -> dict[str, str]:
    return {k: "" if v is None else str(v) for k, v in as_mapping(value).items()}


def parse_ports(ports: list) -> tuple[dict, dict]:
    """Return (ExposedPorts, PortBindings)."""
    exposed: dict = {}
    bindings: dict = {}
    for port in ports or []:
        if isinstance(port, dict):
            target = str(port["target"])
            protocol = port.get("protocol", "tcp")
            published = str(port.get("published") or "")
            host_ip = port.get("host_ip", "")
            pairs = [(target, published)]
        else:
            spec, _, protocol = str(port).partition("/")
            protocol = protocol or "tcp"
            parts = spec.rsplit(":", 2)
            if len(parts) == 3:
                host_ip, published, target = parts
            elif len(parts) == 2:
                host_ip, (published, target) = "", parts
            else:
                host_ip, published, target = "", "", parts[0]

            host_ip = host_ip.strip("[]")
            pairs = _expand_range(target, published)

        for target, published in pairs:
            key = f"{target}/{protocol}"
            exposed[key] = {}
            bindings.setdefault(key, []).append(
                {"HostIp": host_ip, "HostPort": published}
            )

    return exposed, bindings


def _expand_range(target: str, published: str) -> list[tuple[str, str]]:
    if "-" not in target:
        return [(target, published)]

    start, end = (int(x) for x in target.split("-"))
    if published and "-" in published:
        pstart = int(published.split("-")[0])
        return [(str(start + i), str(pstart + i)) for i in range(end - start + 1)]

    return [(str(p), published) for p in range(start, end + 1)]


VOLUME_MODES = {"ro", "rw", "z", "Z", "nocopy", "cached", "delegated", "consistent"}


def split_volume(text: str) -> tuple[str | None, str, str]:
    """Split a short volume `source:target[:mode]` into (source, target, mode).

    Read from the right, so a source with a colon (a drive letter in tests on
    Windows) stays whole. A volume without source is anonymous.
    """
    parts = str(text).split(":")
    mode = ""
    if len(parts) > 2 and set(parts[-1].split(",")) <= VOLUME_MODES:
        mode = parts.pop()

    if len(parts) == 1:
        return None, parts[0], mode

    return ":".join(parts[:-1]), parts[-1], mode


def is_bind_source(source: str) -> bool:
    """A host path (bind mount) rather than a volume name.

    `C:/` is a drive letter, only seen in tests on Windows.
    """
    return source.startswith(("/", ".")) or source[1:3] == ":/"


def _resource_name(specs: dict[str, dict], project: str, key: str) -> str:
    """Docker name of a compose volume or network: its `name`, as is when external,
    else prefixed with the project."""
    spec = specs.get(key) or {}
    if spec.get("name"):
        return spec["name"]

    if spec.get("external"):
        return key

    return f"{project}_{key}"


def _volume_name(model: ComposeModel, name: str) -> str:
    return _resource_name(model.volumes, model.project, name)


def anonymous_mounts(
    config: dict, labels: dict, image_volumes: dict | None, old_mounts: list[dict]
) -> None:
    """Anonymous volumes (`- /data` and the image's own VOLUMEs) as mounts.

    The old container's volume at the same path is used again, as docker compose
    does: without it, every update or recreate would start with an empty one. A
    new one gets the app's labels, so it is known as the app's data.
    """
    host = config.setdefault("HostConfig", {})
    mounts = host.setdefault("Mounts", [])

    def path(target: str) -> str:
        # an image may declare `VOLUME /data/`: the same place as /data
        return posixpath.normpath(target)

    taken = {path(b.split(":")[1]) for b in host.get("Binds") or []}
    taken |= {path(m["Target"]) for m in mounts}
    previous = {
        path(m["Destination"]): m["Name"]
        for m in old_mounts
        if m.get("Type") == "volume" and ANONYMOUS.fullmatch(m.get("Name") or "")
    }
    wanted = {**(config.pop("Volumes", None) or {}), **(image_volumes or {})}
    for target in dict.fromkeys(path(t) for t in wanted):
        if target in taken:
            continue

        if target in previous:
            mounts.append(
                {"Type": "volume", "Source": previous[target], "Target": target}
            )
        else:
            options = {"Labels": labels}
            mounts.append(
                {"Type": "volume", "Target": target, "VolumeOptions": options}
            )

    if not mounts:
        del host["Mounts"]


def parse_volumes(
    model: ComposeModel, service: dict
) -> tuple[list[str], dict, list[dict]]:
    """Return (Binds, anonymous Volumes, Mounts)."""
    binds: list[str] = []
    anonymous: dict = {}
    mounts: list[dict] = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            kind = volume.get("type", "volume")
            source = volume.get("source")
            target = volume["target"]
            mode = "ro" if volume.get("read_only") else "rw"
            if kind == "tmpfs":
                size = size_bytes((volume.get("tmpfs") or {}).get("size"))
                mounts.append(
                    {"Type": "tmpfs", "Target": target}
                    | ({"TmpfsOptions": {"SizeBytes": size}} if size else {})
                )
                continue

            if kind == "bind":
                binds.append(f"{model.resolve(source)}:{target}:{mode}")
                continue

            if not source:
                anonymous[target] = {}
                continue

            options = [mode]
            if (volume.get("volume") or {}).get("nocopy"):
                options.append("nocopy")

            binds.append(f"{_volume_name(model, source)}:{target}:{','.join(options)}")
            continue

        source, target, mode = split_volume(volume)
        mode = mode or "rw"
        if source is None:
            anonymous[target] = {}
            continue

        if is_bind_source(source):
            binds.append(f"{model.resolve(source)}:{target}:{mode}")
        else:
            binds.append(f"{_volume_name(model, source)}:{target}:{mode}")

    return binds, anonymous, mounts


def parse_devices(devices: list) -> list[dict]:
    result = []
    for device in devices or []:
        if isinstance(device, dict):
            result.append(
                {
                    "PathOnHost": device["source"],
                    "PathInContainer": device.get("target", device["source"]),
                    "CgroupPermissions": device.get("permissions", "rwm"),
                }
            )
            continue

        parts = str(device).split(":")
        result.append(
            {
                "PathOnHost": parts[0],
                "PathInContainer": parts[1] if len(parts) > 1 else parts[0],
                "CgroupPermissions": parts[2] if len(parts) > 2 else "rwm",
            }
        )

    return result


def parse_healthcheck(health: dict | None) -> dict | None:
    if not health:
        return None

    if health.get("disable"):
        return {"Test": ["NONE"]}

    test = health.get("test")
    if isinstance(test, str):
        test = ["CMD-SHELL", test]

    result = {"Test": test}
    for key, api in (
        ("interval", "Interval"),
        ("timeout", "Timeout"),
        ("start_period", "StartPeriod"),
        ("start_interval", "StartInterval"),
    ):
        if health.get(key) is not None:
            result[api] = duration_ns(health[key])

    if health.get("retries") is not None:
        result["Retries"] = int(health["retries"])

    return result


def parse_restart(value) -> dict:
    if not value or value == "no":
        return {"Name": "no"}

    name, _, retries = str(value).partition(":")
    policy = {"Name": name}
    if retries:
        policy["MaximumRetryCount"] = int(retries)

    return policy


def depends_on(service: dict) -> dict[str, str]:
    value = service.get("depends_on") or {}
    if isinstance(value, list):
        return {name: "service_started" for name in value}

    return {
        name: (spec or {}).get("condition", "service_started")
        for name, spec in value.items()
    }


def required_dependencies(service: dict) -> set[str]:
    """The services a service can't run without; `required: false` marks one that
    is started first when it is on, and left out when it is off."""
    value = service.get("depends_on") or {}
    if isinstance(value, list):
        return set(value)

    return {
        name
        for name, spec in value.items()
        if (spec or {}).get("required", True) is not False
    }


def service_networks(model: ComposeModel, service: dict) -> dict[str, dict]:
    """Return {network name in Docker: endpoint config} for a service."""
    if service.get("network_mode"):
        return {}

    value = service.get("networks")
    if value is None:
        value = {"default": {}}

    if isinstance(value, list):
        value = {name: {} for name in value}

    result = {}
    for name, spec in value.items():
        spec = spec or {}
        endpoint: dict = {"Aliases": [*spec.get("aliases", [])]}
        ipam = {}
        if spec.get("ipv4_address"):
            ipam["IPv4Address"] = spec["ipv4_address"]

        if spec.get("ipv6_address"):
            ipam["IPv6Address"] = spec["ipv6_address"]

        if ipam:
            endpoint["IPAMConfig"] = ipam

        result[network_name(model, name)] = endpoint

    return result


def network_name(model: ComposeModel, name: str) -> str:
    return _resource_name(model.networks, model.project, name)


def container_name(model: ComposeModel, service_name: str) -> str:
    service = model.services[service_name]
    return service.get("container_name") or f"{model.project}-{service_name}-1"


def build_container_config(
    model: ComposeModel,
    service_name: str,
    containers: dict[str, str] | None = None,
) -> dict:
    """Return the /containers/create body for one service container.

    `containers` maps service names to container ids for `network_mode: service:x`.
    """
    check_service(model, service_name)
    service = model.services[service_name]
    exposed, bindings = parse_ports(service.get("ports"))
    for port in service.get("expose") or []:
        spec = str(port)
        exposed.setdefault(spec if "/" in spec else f"{spec}/tcp", {})

    binds, anonymous, mounts = parse_volumes(model, service)

    deploy = service.get("deploy") or {}
    resources = deploy.get("resources") or {}
    limits = resources.get("limits") or {}
    reservations = resources.get("reservations") or {}

    labels = _labels(service.get("labels"))
    labels.update(
        {
            LABEL_PROJECT: model.project,
            LABEL_SERVICE: service_name,
            LABEL_NUMBER: "1",
            LABEL_ONEOFF: "False",
            LABEL_WORKING_DIR: model.working_dir,
            LABEL_CONFIG_FILES: ",".join(model.config_files),
            LABEL_VERSION: ENGINE_VERSION,
        }
    )
    if model.env_file:
        labels[LABEL_ENV_FILE] = model.env_file

    deps = depends_on(service)
    if deps:
        labels[LABEL_DEPENDS_ON] = ",".join(f"{k}:{v}:false" for k, v in deps.items())

    host: dict = {
        "Binds": binds,
        "PortBindings": bindings,
        "RestartPolicy": parse_restart(service.get("restart")),
        "Devices": parse_devices(service.get("devices")),
        "CapAdd": service.get("cap_add"),
        "CapDrop": service.get("cap_drop"),
        "Privileged": bool(service.get("privileged")),
        "SecurityOpt": _security_opt(service),
        "ExtraHosts": _extra_hosts(service.get("extra_hosts")),
        "Dns": _as_list(service["dns"]) if service.get("dns") else None,
        "DnsSearch": (
            _as_list(service["dns_search"]) if service.get("dns_search") else None
        ),
        "GroupAdd": [str(g) for g in service.get("group_add") or []] or None,
        "Init": service.get("init"),
        "ReadonlyRootfs": bool(service.get("read_only")),
        "IpcMode": service.get("ipc"),
        "PidMode": service.get("pid"),
        "UsernsMode": service.get("userns_mode"),
        "Sysctls": _labels(service.get("sysctls")) or None,
        "Ulimits": _ulimits(service.get("ulimits")),
        "ShmSize": size_bytes(service.get("shm_size")),
        "Memory": size_bytes(service.get("mem_limit") or limits.get("memory")),
        "MemoryReservation": size_bytes(
            service.get("mem_reservation") or reservations.get("memory")
        ),
        "MemorySwap": size_bytes(service.get("memswap_limit")),
        "NanoCpus": int(float(service.get("cpus") or limits.get("cpus") or 0) * 1e9)
        or None,
        "CpuShares": service.get("cpu_shares"),
        "CpusetCpus": service.get("cpuset"),
        "PidsLimit": service.get("pids_limit") or limits.get("pids"),
        "OomScoreAdj": service.get("oom_score_adj"),
        "DeviceRequests": _device_requests(service, reservations),
        "VolumesFrom": _volumes_from(model, service, containers),
        "DeviceCgroupRules": service.get("device_cgroup_rules"),
        "Runtime": service.get("runtime"),
        "CgroupnsMode": service.get("cgroup"),
        "CgroupParent": service.get("cgroup_parent"),
        "CpuPeriod": _micros(service.get("cpu_period")),
        "CpuQuota": _micros(service.get("cpu_quota")),
        "CpuRealtimePeriod": _micros(service.get("cpu_rt_period")),
        "CpuRealtimeRuntime": _micros(service.get("cpu_rt_runtime")),
        "MemorySwappiness": service.get("mem_swappiness"),
        "OomKillDisable": service.get("oom_kill_disable"),
        "StorageOpt": _labels(service.get("storage_opt")) or None,
        "DnsOptions": _as_list(service["dns_opt"]) if service.get("dns_opt") else None,
        "UTSMode": service.get("uts"),
        **_blkio(service.get("blkio_config")),
    }
    mounts += _file_mounts(model, service, "secrets") + _file_mounts(
        model, service, "configs"
    )
    if mounts:
        host["Mounts"] = mounts

    if tmpfs := service.get("tmpfs"):
        host["Tmpfs"] = {
            path: options
            for path, _, options in (str(t).partition(":") for t in _as_list(tmpfs))
        }

    if logging := service.get("logging"):
        host["LogConfig"] = {
            "Type": logging.get("driver", "json-file"),
            "Config": {k: str(v) for k, v in (logging.get("options") or {}).items()},
        }

    networks = service_networks(model, service)
    mode = service.get("network_mode")
    if mode and mode.startswith("service:"):
        target = mode.split(":", 1)[1]
        if not containers or target not in containers:
            raise ComposeError(f"network_mode {mode}: service is not running")

        host["NetworkMode"] = f"container:{containers[target]}"
    elif mode:
        host["NetworkMode"] = mode
    elif networks:
        host["NetworkMode"] = next(iter(networks))

    config: dict = {
        "Image": service["image"],
        "Cmd": _split_command(service.get("command")),
        "Entrypoint": _split_command(service.get("entrypoint")),
        "Env": _environment(service),
        "Labels": labels,
        "User": str(service["user"]) if service.get("user") is not None else None,
        "WorkingDir": service.get("working_dir"),
        "Hostname": service.get("hostname"),
        "Domainname": service.get("domainname"),
        "Tty": bool(service.get("tty")),
        "OpenStdin": bool(service.get("stdin_open")),
        "StopSignal": service.get("stop_signal"),
        "StopTimeout": (
            int(duration_ns(service["stop_grace_period"]) / 1e9)
            if service.get("stop_grace_period")
            else None
        ),
        "Healthcheck": parse_healthcheck(service.get("healthcheck")),
        "ExposedPorts": exposed or None,
        "Volumes": anonymous or None,
        "MacAddress": service.get("mac_address"),
        "HostConfig": _drop_none(host),
    }
    if networks:
        first = next(iter(networks))
        endpoint = dict(networks[first])
        endpoint["Aliases"] = list(
            dict.fromkeys([service_name, *endpoint.get("Aliases", [])])
        )
        config["NetworkingConfig"] = {"EndpointsConfig": {first: endpoint}}

    config = _drop_none(config)
    if SYSTEMPATHS_UNCONFINED in (service.get("security_opt") or []):
        # set after _drop_none: empty lists are the point here
        config["HostConfig"]["MaskedPaths"] = []
        config["HostConfig"]["ReadonlyPaths"] = []

    config["Labels"][LABEL_CONFIG_HASH] = config_hash(config)
    return config


def check_service(model: ComposeModel, name: str) -> None:
    """Refuse a service with keys the engine can't apply.

    Dropping them would quietly change the app (a USB stick or the GPU gone after
    an update), so the app is left as it is and the key is named instead.
    """
    service = model.services[name]
    keys = [
        key
        for key in service
        if key not in SUPPORTED_KEYS
        and key not in IGNORED_KEYS
        and not key.startswith(("x-", "_"))
    ]
    if service.get("scale") not in (None, 1):
        keys.append("scale")

    if keys:
        raise ComposeError(
            f"service '{name}': {', '.join(sorted(keys))} "
            f"{'is' if len(keys) == 1 else 'are'} not supported; "
            "remove it from the compose file"
        )

    for kind in ("secrets", "configs"):
        _file_mounts(model, service, kind)


def _file_mounts(model: ComposeModel, service: dict, kind: str) -> list[dict]:
    """Secrets and configs from files, mounted read-only like docker compose does."""
    defined = getattr(model, kind)
    mounts = []
    for item in service.get(kind) or []:
        spec = {"source": item} if isinstance(item, str) else dict(item or {})
        source = spec.get("source")
        if source not in defined:
            raise ComposeError(f"{kind[:-1]} '{source}' is not defined")

        path = defined[source].get("file")
        if not path:
            raise ComposeError(f"{kind[:-1]} '{source}': only 'file' is supported")

        target = str(spec.get("target") or source)
        if not target.startswith("/"):
            target = f"/run/secrets/{target}" if kind == "secrets" else f"/{target}"

        mounts.append(
            {
                "Type": "bind",
                "Source": model.resolve(path),
                "Target": target,
                "ReadOnly": True,
            }
        )

    return mounts


def _volumes_from(
    model: ComposeModel, service: dict, containers: dict[str, str] | None
) -> list[str] | None:
    """`volumes_from` names services (`db`, `db:ro`) or containers (`container:x`);
    Docker wants container names or ids."""
    result = []
    for entry in _as_list(service.get("volumes_from") or []):
        text = str(entry)
        if text.startswith("container:"):
            result.append(text.removeprefix("container:"))
            continue

        name, _, mode = text.partition(":")
        if name not in model.services:
            raise ComposeError(f"volumes_from: service '{name}' is not defined")

        target = (containers or {}).get(name) or container_name(model, name)
        result.append(f"{target}:{mode}" if mode else target)

    return result or None


def _micros(value) -> int | None:
    """CPU periods: microseconds, or a duration like `10ms`."""
    if value is None:
        return None

    text = str(value)
    if text.lstrip("-").isdigit():
        return int(text)

    return int(duration_ns(text) / 1000)


def _blkio(value: dict | None) -> dict:
    if not value:
        return {}

    def rates(key: str, size: bool) -> list[dict] | None:
        return [
            {
                "Path": d["path"],
                "Rate": size_bytes(d["rate"]) if size else int(d["rate"]),
            }
            for d in value.get(key) or []
        ] or None

    return {
        "BlkioWeight": value.get("weight"),
        "BlkioWeightDevice": [
            {"Path": d["path"], "Weight": int(d["weight"])}
            for d in value.get("weight_device") or []
        ]
        or None,
        "BlkioDeviceReadBps": rates("device_read_bps", True),
        "BlkioDeviceWriteBps": rates("device_write_bps", True),
        "BlkioDeviceReadIOps": rates("device_read_iops", False),
        "BlkioDeviceWriteIOps": rates("device_write_iops", False),
    }


def _security_opt(service: dict) -> list[str] | None:
    """Security options for the API; `systempaths=unconfined` is CLI-only.

    The docker CLI turns it into empty MaskedPaths and ReadonlyPaths instead.
    """
    options = [
        str(o) for o in service.get("security_opt") or [] if o != SYSTEMPATHS_UNCONFINED
    ]
    return options or None


def config_hash(config: dict) -> str:
    data = json.dumps(
        {k: v for k, v in config.items() if k != "Labels"}
        | {
            "Labels": {
                k: v
                for k, v in config.get("Labels", {}).items()
                if k != LABEL_CONFIG_HASH
            }
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _drop_none(data: dict) -> dict:
    return {k: v for k, v in data.items() if v is not None and v != [] and v != {}}


def _extra_hosts(value) -> list[str] | None:
    if not value:
        return None

    if isinstance(value, dict):
        return [f"{k}:{v}" for k, v in value.items()]

    return [str(v).replace("=", ":", 1) for v in value]


def _ulimits(value) -> list[dict] | None:
    if not value:
        return None

    result = []
    for name, limit in value.items():
        if isinstance(limit, dict):
            result.append(
                {"Name": name, "Soft": int(limit["soft"]), "Hard": int(limit["hard"])}
            )
        else:
            result.append({"Name": name, "Soft": int(limit), "Hard": int(limit)})

    return result


def _device_requests(service: dict, reservations: dict) -> list[dict] | None:
    """GPU and other device reservations; no count and no ids means all devices."""
    requests = []
    for device in reservations.get("devices") or []:
        count = device.get("count")
        if count == "all" or (count is None and not device.get("device_ids")):
            count = -1

        requests.append(
            _drop_none(
                {
                    "Driver": device.get("driver"),
                    "Count": count,
                    "DeviceIDs": device.get("device_ids"),
                    "Capabilities": [device.get("capabilities") or ["gpu"]],
                    "Options": device.get("options"),
                }
            )
        )

    if gpus := service.get("gpus"):
        count = -1 if gpus == "all" else int(gpus)
        requests.append({"Count": count, "Capabilities": [["gpu"]]})

    return requests or None


def start_order(model: ComposeModel, services: list[str] | None = None) -> list[str]:
    """Services sorted so dependencies come first."""
    wanted = list(services or model.services)
    order: list[str] = []
    visiting: set[str] = set()

    def visit(name: str):
        if name in order:
            return

        if name in visiting:
            raise ComposeError(f"dependency cycle at service '{name}'")

        visiting.add(name)
        service = model.services.get(name, {})
        # the containers a service takes files or its network from come first too
        used = [
            str(e).split(":")[0] for e in _as_list(service.get("volumes_from") or [])
        ]
        mode = str(service.get("network_mode") or "")
        if mode.startswith("service:"):
            used.append(mode.split(":", 1)[1])

        for dep in [*depends_on(service), *used]:
            if dep in model.services:
                visit(dep)

        visiting.discard(name)
        order.append(name)

    for name in wanted:
        visit(name)

    return order


# --- applying ---


Progress = Callable[[str, float | None], None]


class ComposeEngine:
    """Apply a ComposeModel through the Docker API."""

    def __init__(self, client: DockerClient):
        self.client = client

    async def project_containers(self, project: str) -> list[dict]:
        return [
            c
            for c in await self.client.async_containers(all=True)
            if (c.get("Labels") or {}).get(LABEL_PROJECT) == project
            and (c.get("Labels") or {}).get(LABEL_ONEOFF) != "True"
        ]

    async def async_pull(
        self,
        model: ComposeModel,
        progress: Progress | None = None,
        services: list[str] | None = None,
    ) -> None:
        """Pull the images of the project, or of the given services."""
        images = list(
            dict.fromkeys(
                service["image"]
                for name, service in model.services.items()
                if service.get("pull_policy") not in ("never", "build")
                and (services is None or name in services)
            )
        )
        if not images:
            return

        done = 0

        async def pull(image: str) -> None:
            nonlocal done
            await self.async_pull_image(image)
            done += 1
            if progress:
                progress(f"Pulled {image}", done / len(images))

        # images download side by side; containers are still created in order. All
        # pulls end before an error is raised, so none is left running unwatched.
        results = await asyncio.gather(
            *(pull(image) for image in images), return_exceptions=True
        )
        if errors := [r for r in results if isinstance(r, BaseException)]:
            raise errors[0]

    async def async_pull_image(self, image: str) -> None:
        async for _ in self.client.async_image_pull(image):
            pass

    async def _ensure_networks(self, model: ComposeModel, names: set[str]) -> None:
        existing = {n["Name"] for n in await self.client.async_networks()}
        for key in {"default", *model.networks}:
            name = network_name(model, key)
            if name not in names or name in existing:
                continue

            spec = model.networks.get(key) or {}
            if spec.get("external"):
                raise ComposeError(f"external network {name} not found")

            body = _drop_none(
                {
                    "Name": name,
                    "Driver": spec.get("driver", "bridge"),
                    "Options": spec.get("driver_opts"),
                    "Internal": spec.get("internal"),
                    "Attachable": spec.get("attachable"),
                    "EnableIPv6": spec.get("enable_ipv6"),
                    "Labels": {
                        **_labels(spec.get("labels")),
                        LABEL_PROJECT: model.project,
                        LABEL_NETWORK: key,
                        LABEL_VERSION: ENGINE_VERSION,
                    },
                }
            )
            if ipam := spec.get("ipam"):
                body["IPAM"] = {
                    "Driver": ipam.get("driver", "default"),
                    "Config": [
                        _drop_none(
                            {
                                "Subnet": c.get("subnet"),
                                "Gateway": c.get("gateway"),
                                "IPRange": c.get("ip_range"),
                            }
                        )
                        for c in ipam.get("config") or []
                    ],
                }

            await self.client.async_network_create(body)

    async def _ensure_volumes(self, model: ComposeModel) -> None:
        existing = {v["Name"] for v in await self.client.async_volumes()}
        for key, spec in model.volumes.items():
            name = _volume_name(model, key)
            if name in existing:
                continue

            if spec.get("external"):
                raise ComposeError(f"external volume {name} not found")

            await self.client.async_volume_create(
                _drop_none(
                    {
                        "Name": name,
                        "Driver": spec.get("driver", "local"),
                        "DriverOpts": spec.get("driver_opts"),
                        "Labels": {
                            **_labels(spec.get("labels")),
                            LABEL_PROJECT: model.project,
                            LABEL_VOLUME: key,
                            LABEL_VERSION: ENGINE_VERSION,
                        },
                    }
                )
            )

    async def async_image_id(self, image: str) -> str:
        """Id of a local image; pulled first when missing."""
        return (await self._async_image(image))["Id"]

    async def _async_image(self, image: str) -> dict:
        info = await self.client.async_image_inspect(image)
        if info is None:
            await self.async_pull_image(image)
            info = await self.client.async_image_inspect(image)

        if info is None:
            raise ComposeError(f"image {image} not found")

        return info

    async def async_wait_for(
        self, container_id: str, condition: str, name: str
    ) -> None:
        if condition == "service_started":
            return

        loop = asyncio.get_running_loop()
        deadline = loop.time() + HEALTH_TIMEOUT
        while loop.time() < deadline:
            state = (await self.client.async_container_inspect(container_id)).get(
                "State"
            ) or {}
            if condition == "service_healthy":
                health = (state.get("Health") or {}).get("Status")
                if health == "healthy" or (health is None and state.get("Running")):
                    return

                if health == "unhealthy":
                    raise ComposeError(f"dependency {name} is unhealthy")

                if state.get("Status") in ("exited", "dead"):
                    raise ComposeError(f"dependency {name} stopped")
            elif (
                condition == "service_completed_successfully"
                and state.get("Status") == "exited"
            ):
                if state.get("ExitCode") == 0:
                    return

                raise ComposeError(f"dependency {name} failed")

            await asyncio.sleep(2)

        raise ComposeError(f"timeout waiting for {name} ({condition})")

    async def async_up(
        self,
        model: ComposeModel,
        services: list[str] | None = None,
        force_recreate: bool = False,
        remove_orphans: bool = True,
        progress: Progress | None = None,
        skip: set[str] | None = None,
        started: list[str] | None = None,
        kept: dict[str, str] | None = None,
        create_only: set[str] | None = None,
    ) -> None:
        """Create or update the project, like `docker compose up -d`.

        `started` gets the services whose new container started: from then on the
        new version may have changed its data (a database migration). With `kept`,
        a replaced container is stopped and kept instead of removed (service: id).
        The containers of `create_only` services (jobs) are made, not started.
        """
        order = start_order(model, services)
        for name in order:
            check_service(model, name)  # before any container is touched

        await self._ensure_volumes(model)
        needed = set()
        for name in order:
            needed.update(service_networks(model, model.services[name]))

        await self._ensure_networks(model, needed)

        existing = await self.project_containers(model.project)
        by_service: dict[str, list[dict]] = {}
        for raw in existing:
            by_service.setdefault(raw["Labels"].get(LABEL_SERVICE), []).append(raw)

        orphans = remove_orphans and services is None
        # a variant takes the place of the one that ran: {service: its containers}
        replaced = {
            member: [
                raw
                for other in group.values()
                if other not in model.services
                for raw in by_service.get(other, [])
            ]
            for group in model.definition.groups.values()
            for member in group.values()
            if member in model.services
        }
        # and a service of the same container name that is gone takes its with it
        names = {f"/{container_name(model, name)}": name for name in order}
        for service, containers in by_service.items():
            if service in model.services or service in model.inactive:
                continue

            for raw in containers:
                if orphans and (name := names.get(raw["Names"][0])):
                    replaced.setdefault(name, []).append(raw)

        running: dict[str, str] = {}
        for index, name in enumerate(order):
            if progress:
                progress(f"Starting {name}", index / max(len(order), 1))

            for dep, condition in depends_on(model.services[name]).items():
                if dep in running:
                    await self.async_wait_for(running[dep], condition, dep)

            if skip and name in skip:
                # not recreated, but up like the rest of the app (an update of a
                # stopped app starts it); also there for `network_mode: service:x`
                if current := by_service.get(name):
                    if current[0].get("State") != "running" and not (
                        create_only and name in create_only
                    ):
                        await self.client.async_container_action(
                            current[0]["Id"], "start"
                        )

                    running[name] = current[0]["Id"]

                continue

            running[name] = await self._apply_service(
                model,
                name,
                by_service.get(name, []),
                running,
                force_recreate,
                started,
                kept,
                start=not (create_only and name in create_only),
                replaced=replaced.get(name),
            )

        if orphans:
            gone = {raw["Id"] for containers in replaced.values() for raw in containers}
            for service, containers in by_service.items():
                if service not in model.services and service not in model.inactive:
                    for raw in containers:
                        if raw["Id"] in gone:
                            continue

                        _LOGGER.info("Removing orphan container %s", raw["Names"][0])
                        await self.async_remove(raw["Id"])

    async def _apply_service(
        self,
        model: ComposeModel,
        name: str,
        current: list[dict],
        running: dict[str, str],
        force: bool,
        started: list[str] | None = None,
        kept: dict[str, str] | None = None,
        start: bool = True,
        replaced: list[dict] | None = None,
    ) -> str:
        """Bring one service up. The containers of `replaced` (another variant of the
        service) make place for it: they can have the same name and ports. They come
        back when it doesn't start."""
        config = build_container_config(model, name, running)
        image = await self._async_image(config["Image"])
        image_id = image["Id"]
        wanted_hash = config["Labels"][LABEL_CONFIG_HASH]

        target = container_name(model, name)
        temporary = f"{target}{NEW_SUFFIX}"
        keep = None
        old = []
        for raw in current:
            labels = raw.get("Labels") or {}
            if raw.get("Names") in ([f"/{temporary}"], [f"/{target}{OLD_SUFFIX}"]):
                # left over from an earlier run that failed half way
                await self.async_remove(raw["Id"])
            elif (
                not force
                and keep is None
                and labels.get(LABEL_CONFIG_HASH) == wanted_hash
                and raw.get("ImageID") == image_id
            ):
                keep = raw
            else:
                old.append(raw)

        if keep is not None:
            for raw in [*old, *(replaced or [])]:
                await self.async_remove(raw["Id"])

            if start and keep.get("State") != "running":
                await self.client.async_container_action(keep["Id"], "start")

            return keep["Id"]

        anonymous_mounts(
            config,
            {LABEL_PROJECT: model.project, LABEL_SERVICE: name},
            (image.get("Config") or {}).get("Volumes"),
            [m for raw in old for m in raw.get("Mounts") or []],
        )
        # create before removing the old container: a config that Docker refuses
        # leaves the running app as it is
        replacing = bool(old or replaced)
        container_id = await self.client.async_container_create(
            temporary if replacing else target, config
        )
        aside: list[dict] = []
        try:
            for raw in replaced or []:
                aside.append(raw)
                await self._set_aside(raw)

            await self._put_in_place(
                model, name, container_id, old, kept, target if replacing else None
            )
            if start:
                await self.client.async_container_action(container_id, "start")
        except DockerError:
            if aside:
                await self._bring_back(container_id, aside)

            raise

        for raw in aside:
            await self.async_remove(raw["Id"])

        if start and started is not None:
            started.append(name)

        return container_id

    async def _set_aside(self, raw: dict) -> None:
        await self.async_stop(raw["Id"])
        name = raw["Names"][0].lstrip("/")
        if not name.endswith(OLD_SUFFIX):
            await self.client.async_container_rename(raw["Id"], f"{name}{OLD_SUFFIX}")

    async def _bring_back(self, container_id: str, aside: list[dict]) -> None:
        """Remove the new container, and start the ones it was to replace."""
        try:
            await self.async_remove(container_id)
            for raw in aside:
                name = raw["Names"][0].lstrip("/").removesuffix(OLD_SUFFIX)
                await self.client.async_container_rename(raw["Id"], name)
                if raw.get("State") == "running":
                    await self.client.async_container_action(raw["Id"], "start")
        except DockerError as err:
            _LOGGER.error("The container that ran before can't be put back: %s", err)

    async def _put_in_place(
        self,
        model: ComposeModel,
        name: str,
        container_id: str,
        old: list[dict],
        kept: dict[str, str] | None,
        target: str | None,
    ) -> None:
        """Remove the old containers of a service, give the new one its name
        (`target`, when it was made with another one) and its other networks."""
        if kept is not None and old:
            # stopped and set aside, to be started again if the new one fails
            await self.async_stop(old[0]["Id"])
            await self.client.async_container_rename(
                old[0]["Id"], f"{container_name(model, name)}{OLD_SUFFIX}"
            )
            kept[name] = old.pop(0)["Id"]

        for raw in old:
            await self.async_remove(raw["Id"])

        if target:
            await self.client.async_container_rename(container_id, target)

        networks = service_networks(model, model.services[name])
        for extra in list(networks)[1:]:
            endpoint = dict(networks[extra])
            endpoint["Aliases"] = list(
                dict.fromkeys([name, *endpoint.get("Aliases", [])])
            )
            await self.client.async_network_connect(extra, container_id, endpoint)

    async def async_stop(self, container_id: str) -> None:
        """Stop gracefully (honors the stop timeout); a stopped one is fine."""
        try:
            await self.client.async_container_action(container_id, "stop")
        except DockerError as err:
            if err.status not in (304, 404):
                raise

    async def async_remove(self, container_id: str, volumes: bool = False) -> None:
        """Stop gracefully, then remove."""
        await self.async_stop(container_id)
        await self.client.async_container_remove(container_id, volumes)

    async def async_down(self, project: str, volumes: bool = False) -> None:
        """Remove the containers and networks of the project, and its volumes if asked."""
        for raw in await self.project_containers(project):
            await self.async_remove(raw["Id"], volumes)

        for network in await self.client.async_networks():
            if (network.get("Labels") or {}).get(LABEL_PROJECT) == project:
                try:
                    await self.client.async_network_remove(network["Id"])
                except DockerError as err:
                    _LOGGER.debug("Network %s kept: %s", network["Name"], err)

        if volumes:
            for volume in await self.client.async_volumes():
                if (volume.get("Labels") or {}).get(LABEL_PROJECT) != project:
                    continue

                try:
                    await self.client.async_volume_remove(volume["Name"])
                except DockerError as err:
                    if err.status != 409:
                        raise

                    # shared with a container of another app: it stays for that one
                    _LOGGER.warning("Volume %s kept: %s", volume["Name"], err.message)
