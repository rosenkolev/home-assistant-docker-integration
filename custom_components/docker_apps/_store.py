"""App store repositories: CasaOS and Runtipi, read from repository archives.

Every source is turned into the same normalized `StoreApp`. Rendering an app gives a
plain compose file plus a `.env`, so installed apps are ordinary compose projects.
"""

# cspell:words fqdnip

# cspell:words armhf armv Baïkal dbgate dotenv Selkies sysctls ulimits

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import secrets
import string
import tarfile
import unicodedata
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields

import yaml

from ._compose import resolve_extends
from ._definition import KEY as DEFINITION_KEY
from ._definition import parse_definition
from ._i18n import english as _localized
from ._i18n import other_languages as _other_languages
from ._i18n import pick_translation
from ._i18n import text as _text
from ._models import split_image
from ._variants import variant_info
from ._versions import parse_tag
from ._yaml import safe_load

_LOGGER = logging.getLogger(__name__)
KIND_CASAOS = "casaos"
KIND_RUNTIPI = "runtipi"
KIND_DOCKER_APPS = "docker_apps"
KINDS = (KIND_CASAOS, KIND_RUNTIPI, KIND_DOCKER_APPS)

ARCH_ALIASES = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm", "armhf": "arm"}
_GITHUB = re.compile(r"^https://github\.com/([^/]+)/([^/#?]+?)(?:\.git)?/?$")
_SAFE_ID = re.compile(r"[^a-z0-9_-]+")
_TEMPLATE_VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")
# linuxserver.io desktop images (Selkies) serve HTTP on 3000 and HTTPS on 3001; the
# desktop stream only works over HTTPS
LINUXSERVER_IMAGES = ("linuxserver/", "lscr.io/linuxserver/", "ghcr.io/linuxserver/")


@dataclass
class StoreVariable:
    key: str
    label: str
    type: str = "text"  # Runtipi field type: random is generated, others are asked
    default: str | None = None
    required: bool = False
    min: int | None = None
    # the optional services it is for: asked only when one of them is on
    services: list[str] | None = None

    def asked(self, on: set[str]) -> bool:
        """Whether the install asks for it, with these services on."""
        return self.services is None or bool(set(self.services) & on)


_RELEASE = re.compile(r"v?(\d+(?:\.\d+)*)")


def _release(version: str | None) -> tuple[int, ...] | None:
    """The leading version numbers: v3.4.1-rknn and 3.4.1 are (3, 4, 1)."""
    match = _RELEASE.match(version or "")
    return tuple(int(n) for n in match[1].split(".")) if match else None


def compare_releases(a: str | None, b: str | None) -> int | None:
    """1, 0 or -1 as release a is newer, the same or older than b; None when
    either has no version numbers. 2.1 is 2.1.0, so 2.0.9 is older."""
    first, second = _release(a), _release(b)
    if not first or not second:
        return None

    size = max(len(first), len(second))
    first += (0,) * (size - len(first))
    second += (0,) * (size - len(second))
    return (first > second) - (first < second)


@dataclass
class StoreApp:
    id: str
    repo_id: str
    app_id: str
    kind: str
    name: str
    version: str
    package_version: str
    tagline: str = ""
    description: str = ""
    # notes for the user, such as the first login (CasaOS `tips.before_install`)
    tips: str = ""
    icon: str | None = None
    categories: list[str] = field(default_factory=list)
    architectures: list[str] = field(default_factory=list)
    website: str | None = None
    source: str | None = None
    author: str = ""  # who makes the app
    release_notes: str | None = None
    # a page about the new version, from the store
    release_url: str | None = None
    content_hash: str | None = None
    main_service: str | None = None
    web_port: int | None = None
    web_path: str = "/"
    web_target: int | None = None  # container port of the web UI
    web_scheme: str = "http"
    variables: list[StoreVariable] = field(default_factory=list)
    compose: str | None = None
    # the Runtipi data folder (path in it: text), copied into APP_DATA_DIR/data
    files: dict[str, str] = field(default_factory=dict)
    # other languages of the texts (TRANSLATED): {"name": {"de-de": ...}}
    translations: dict[str, dict[str, str]] = field(default_factory=dict)
    # package_version is x-docker-apps.revision: a number raised with each change
    has_revision: bool = False

    def text(self, name: str, language: str | None) -> str | None:
        """A text (name, tagline, ...) in a Home Assistant language, else English."""
        return pick_translation(self.translations.get(name) or {}, language) or getattr(
            self, name
        )

    def localized(self, language: str | None) -> dict[str, str | None]:
        """The texts in a language, to show."""
        return {name: self.text(name, language) for name in TRANSLATED}

    def as_dict(self, with_compose: bool = True) -> dict:
        data = asdict(self)
        if not with_compose:
            data.pop("compose")
            data.pop("files")

        return data

    @classmethod
    def from_dict(cls, data: dict) -> StoreApp:
        # a catalog saved by another version: fields it doesn't know are left out
        known = {f.name for f in fields(cls)}
        data = {k: v for k, v in data.items() if k in known}
        data["variables"] = [StoreVariable(**v) for v in data.get("variables") or []]
        return cls(**data)

    def supports(self, arch: str) -> bool:
        if not self.architectures:
            return True

        arch = ARCH_ALIASES.get(arch, arch)
        return arch in {ARCH_ALIASES.get(a, a) for a in self.architectures}

    def is_newer_than(
        self,
        package_version: str | None,
        content_hash: str | None,
        version: str | None = None,
        revision: bool = False,
    ) -> bool:
        """Whether this package is an update of the installed one: its package
        version and content hash, its app version, and whether its package
        version is a revision (`x-docker-apps.revision`)."""
        if package_version is None:
            return False

        # the app version first: without one in the store the package version is
        # a hash, and only the image tag says 0.4.0 is older than 0.4.4. Its
        # numbers count: an install recorded 2.1.4-alpine, the store says 2.1.4.
        order = compare_releases(self.version, version)
        if order:
            return order > 0  # never an older version

        if self.has_revision:
            # a Runtipi install always recorded its tipi_version
            revision = revision or self.kind == KIND_RUNTIPI
            if revision and package_version.isdigit():
                return int(self.package_version) > int(package_version)

            if order == 0:
                # installed at this version before the store numbered its
                # packages: what the store then had became its first revision
                return int(self.package_version) > 1

            # installed before, at a version that can't be compared
            return self._changed(package_version, content_hash)

        mine, theirs = self.package_version, package_version
        if "sha256:" not in (mine[:7], theirs[:7]):
            store_tag, installed_tag = parse_tag(mine), parse_tag(theirs)
            # same shape, such as Runtipi's tipi_version 241 and 240
            if (
                store_tag
                and installed_tag
                and store_tag[0] == installed_tag[0]
                and store_tag[1] != installed_tag[1]
            ):
                return store_tag[1] > installed_tag[1]

        return self._changed(package_version, content_hash)

    def _changed(self, package_version: str, content_hash: str | None) -> bool:
        if self.content_hash and content_hash:
            return self.content_hash != content_hash

        return self.package_version != package_version


@dataclass
class StoreInfo:
    """What a repository says about itself: CasaOS `store-config.json`, Docker
    Apps `repository.yaml`. Runtipi repositories have no such file."""

    name: str = ""
    description: str = ""
    icon: str | None = None
    maintainer: str = ""
    url: str | None = None
    # other languages: {"name": {"de-de": ...}, "description": {...}}
    translations: dict[str, dict[str, str]] = field(default_factory=dict)

    def text(self, name: str, language: str | None) -> str:
        return pick_translation(self.translations.get(name) or {}, language) or getattr(
            self, name
        )

    @classmethod
    def from_dict(cls, data: dict) -> StoreInfo:
        return cls(**data)


def parse_store_info(text: str) -> StoreInfo | None:
    """A store's own file (JSON is YAML too); no name is no info."""
    data = safe_load(text)
    if not isinstance(data, dict):
        return None

    name = _localized(data.get("name"))
    if not name:
        return None

    description = _localized(data.get("description"))
    translations = {
        key: other
        for key, english in (("name", name), ("description", description))
        if (other := _other_languages(data.get(key), english))
    }
    return StoreInfo(
        name=name,
        description=description,
        icon=_link(data.get("icon")),
        maintainer=_text(data.get("maintainer")),
        url=_link(data.get("url")),
        translations=translations,
    )


def safe_id(value: str) -> str:
    # accents become plain letters: Baïkal is baikal, not ba-kal
    plain = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    return _SAFE_ID.sub("-", plain.lower()).strip("-") or "app"


# a project name is part of container, network and host names (63 at most in DNS)
MAX_APP_KEY = 63


def name_problem(name: str) -> str | None:
    """Why a name chosen for an app can't be its folder and project name."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    if not _SAFE_ID.sub("", plain.lower()).strip("-"):
        return "Use Latin letters or digits in the name."

    if len(safe_id(name)) > MAX_APP_KEY:
        return f"The name is too long: {MAX_APP_KEY} characters at most."

    return None


def repo_id_for(url: str) -> str:
    match = _GITHUB.match(url)
    base = f"{match[1]}-{match[2]}" if match else url
    return safe_id(base)[:40] + "-" + hashlib.sha1(url.encode()).hexdigest()[:6]


def raw_file_url(url: str) -> str | None:
    """Base URL of single files in a GitHub repository, or None."""
    if match := _GITHUB.match(url):
        return f"https://raw.githubusercontent.com/{match[1]}/{match[2]}/HEAD"

    return None


def archive_url(url: str) -> str:
    """Turn a GitHub repository URL into its tarball URL; other URLs stay."""
    if match := _GITHUB.match(url):
        return f"https://codeload.github.com/{match[1]}/{match[2]}/tar.gz/HEAD"

    return url


def archive_urls(url: str, kind: str) -> list[str]:
    """The downloads to try, in order.

    A CasaOS store on GitHub publishes its apps as a small main.zip release, the
    file CasaOS itself reads; the whole repository can be hundreds of MB of images.
    """
    match = _GITHUB.match(url)
    if match and kind == KIND_CASAOS:
        release = f"https://github.com/{match[1]}/{match[2]}/releases/latest/download/main.zip"
        return [release, archive_url(url)]

    return [archive_url(url)]


# texts of a store app a store can give per language
TRANSLATED = ("name", "tagline", "description", "tips", "release_notes")


# --- store fields: cleaned to their type, a store can hold anything ---

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FIELD_TYPES = {
    "text", "password", "email", "number", "fqdn", "ip", "fqdnip", "url",
    "random", "boolean",
}  # fmt: skip


def _texts(value) -> list[str]:
    """A list of texts; one text is a list of one."""
    items = value if isinstance(value, list) else [value]
    return [text for text in map(_text, items) if text]


def _link(value) -> str | None:
    """Only web links: `javascript:` and the like would run in Home Assistant."""
    text = _text(value).strip()
    return text if text.lower().startswith(("http://", "https://")) else None


def _web_path(value) -> str:
    """A path on the app's own address: `@evil.example/` would lead elsewhere."""
    text = _text(value).strip()
    return text if text.startswith("/") and not text.startswith("//") else "/"


def _port(value) -> int | None:
    text = _text(value).strip()
    return int(text) if text.isdigit() and 0 < int(text) < 65536 else None


def _int(value) -> int | None:
    text = _text(value).strip()
    return int(text) if text.lstrip("-").isdigit() else None


def _hash(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8"))

    return "sha256:" + digest.hexdigest()[:32]


def _port_pairs(service: dict) -> list[tuple[str, str]]:
    """(published, target) of each port of a compose service, as text."""
    pairs = []
    for port in service.get("ports") or []:
        if isinstance(port, dict):
            pairs.append((str(port.get("published") or ""), str(port.get("target"))))
        else:
            parts = str(port).split("/")[0].split(":")
            pairs.append((parts[-2] if len(parts) >= 2 else "", parts[-1]))

    return pairs


def web_endpoint(
    service: dict, published: str | None, scheme: str | None = None
) -> tuple[int | None, int | None, str]:
    """(host port, container port, scheme) of the web UI of a store app.

    `published` is the host port the store names for the web UI. The scheme comes
    from the store, or from the image when it is known to need HTTPS.
    """
    pairs = _port_pairs(service)
    target = next((t for p, t in pairs if published and p == published), None)
    image = str(service.get("image") or "")
    if target == "3000" and image.startswith(LINUXSERVER_IMAGES):
        https = next((p for p, t in pairs if t == "3001"), None)
        if https is not None:
            return (int(https) if https.isdigit() else None), 3001, "https"

    return (
        int(published) if published and published.isdigit() else None,
        int(target) if target and target.isdigit() else None,
        scheme if scheme in ("http", "https") else "http",
    )


# --- CasaOS ---


def parse_casaos_compose(text: str, repo_id: str) -> StoreApp | None:
    data = safe_load(text) or {}
    meta = data.get("x-casaos") if isinstance(data, dict) else None
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(meta, dict) or not meta or not isinstance(services, dict):
        return None

    if not services:
        return None

    app_id = safe_id(
        _text(meta.get("id")) or _text(data.get("name")) or str(next(iter(services)))
    )
    port = _text(meta.get("port_map")).strip()
    main_name = _text(meta.get("main")) or None
    # some stores (BigBear) have no version: show the main image tag instead
    main = services.get(main_name) or next(iter(services.values()))
    main = main if isinstance(main, dict) else {}
    version = _text(meta.get("version")) or split_image(_text(main.get("image")))[1]
    web_port, web_target, web_scheme = web_endpoint(
        main, port, _text(meta.get("scheme")).lower()
    )
    app = StoreApp(
        id=f"{repo_id}.{app_id}",
        repo_id=repo_id,
        app_id=app_id,
        kind=KIND_CASAOS,
        name=_localized(meta.get("title")) or app_id,
        version=version or "",
        package_version=_text(meta.get("version")) or _hash(text),
        tagline=_localized(meta.get("tagline")),
        description=_localized(meta.get("description")),
        tips=_localized(tips.get("before_install"))
        if isinstance(tips := meta.get("tips"), dict)
        else "",
        icon=_link(meta.get("icon")),
        categories=_texts(meta.get("category")),
        architectures=_texts(meta.get("architectures")),
        website=_link(meta.get("website")),
        source=_link(meta.get("repo")),
        author=_text(meta.get("developer")) or _text(meta.get("author")),
        release_notes=_localized(meta.get("release_notes")) or None,
        content_hash=_hash(text),
        main_service=main_name,
        web_port=web_port,
        web_path=_web_path(meta.get("index")),
        web_target=web_target,
        web_scheme=web_scheme,
        compose=text,
    )
    app.translations = _app_translations(
        app,
        {
            "name": meta.get("title"),
            "tagline": meta.get("tagline"),
            "description": meta.get("description"),
            "tips": tips.get("before_install") if isinstance(tips, dict) else None,
            "release_notes": meta.get("release_notes"),
        },
    )
    return fill_info(app, data)


def _app_translations(app: StoreApp, values: dict) -> dict[str, dict[str, str]]:
    """The other languages of each text that has them."""
    result = {}
    for name, value in values.items():
        if other := _other_languages(value, getattr(app, name) or ""):
            result[name] = other

    return result


def render_casaos(
    app: StoreApp, project: str, data_dir: str, data_root: str, own_folder: bool = True
) -> dict:
    """`own_folder`: the folder the app names (/DATA/AppData/memos) is its data
    folder. Most apps name it, so installed under another name that would be the
    folder of another app. Off for updates of apps installed before, which keep
    their data where it is."""
    data = safe_load(app.compose or "") or {}
    data.pop("x-casaos", None)
    original = str(data.get("name") or "") if own_folder else ""
    data["name"] = project
    for service in (data.get("services") or {}).values():
        if isinstance(service, dict):
            service.pop("x-casaos", None)

    text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    for name in ("$AppID", "${AppID}", *([original] if original else [])):
        # the whole folder name: /DATA/AppData/memos2 is not memos
        text = re.sub(
            re.escape(f"/DATA/AppData/{name}") + r"(?![\w.-])",
            lambda _: data_dir,
            text,
        )

    text = text.replace("/DATA/AppData/", f"{data_root}/").replace(
        "/DATA/", f"{data_root}/"
    )
    return safe_load(text)


def service_notes(
    compose: str | None, language: str | None = None, facts: set[str] | None = None
) -> list[dict]:
    """Each service with its image and the notes a store gives for it: a
    description (`x-docker-apps`), and what its variables, ports and folders are
    for (CasaOS `x-casaos`). Installs drop these keys, so they come from the store.
    The variants of a service are listed with it; `facts` is the host's hardware."""
    try:
        data = safe_load(compose or "") or {}
    except yaml.YAMLError:
        return []

    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return []

    definition = parse_definition(data)
    groups = definition.groups
    images = {
        str(name): _text(spec.get("image"))
        for name, spec in services.items()
        if isinstance(spec, dict)
    }
    result = []
    for name, spec in services.items():
        spec = spec if isinstance(spec, dict) else {}
        own = definition.services[str(name)]
        if own.variant:
            continue

        casaos = spec.get("x-casaos")
        casaos = casaos if isinstance(casaos, dict) else {}
        notes = {}
        for kind in ("envs", "ports", "volumes"):
            items = casaos.get(kind)
            notes[kind] = [
                {"name": _text(item.get("container")), "description": text}
                for item in (items if isinstance(items, list) else [])
                if isinstance(item, dict)
                and _text(item.get("container"))
                and (text := _localized(item.get("description")))
            ]

        result.append(
            {
                "name": str(name),
                "image": _text(spec.get("image")),
                "description": own.text(language),
                "optional": own.optional,
                "enabled": own.enabled,
                **notes,
                **(
                    variant_info(definition, str(name), images, facts, language)
                    if name in groups
                    else {}
                ),
            }
        )

    return result


# --- Runtipi ---


def parse_runtipi(
    config_text: str,
    compose_text: str | None,
    dynamic_text: str | None,
    repo_id: str,
    description: str = "",
) -> StoreApp | None:
    config = json.loads(config_text)
    if not isinstance(config, dict):
        return None

    if not config.get("available", True) or config.get("deprecated"):
        return None

    app_id = safe_id(_text(config.get("id")))
    if not _text(config.get("id")):
        return None

    # Runtipi uses one file: docker-compose.yml in its new format (with x-runtipi),
    # else docker-compose.json. An old docker-compose.yml next to the json is kept
    # for old Runtipi versions only and is often out of date.
    yml = (safe_load(compose_text) if compose_text else None) or {}
    if dynamic_text and not (isinstance(yml, dict) and "x-runtipi" in yml):
        compose = yaml.safe_dump(
            runtipi_dynamic_to_compose(json.loads(dynamic_text)),
            sort_keys=False,
            allow_unicode=True,
        )
    else:
        compose = compose_text

    if compose is None:
        return None

    compose = _publish_main_port(compose)

    fields = config.get("form_fields")
    variables = [
        StoreVariable(
            key=field_["env_variable"],
            label=_text(field_.get("label")) or field_["env_variable"],
            type=(field_.get("type") if field_.get("type") in FIELD_TYPES else "text"),
            default=(
                str(field_["default"])
                if isinstance(field_.get("default"), (str, int, float))
                else None
            ),
            required=bool(field_.get("required")),
            min=_int(field_.get("min")),
        )
        for field_ in (fields if isinstance(fields, list) else [])
        # the name goes into .env: anything else could add lines to it
        if isinstance(field_, dict)
        and isinstance(field_.get("env_variable"), str)
        and _ENV_NAME.fullmatch(field_["env_variable"])
    ]

    loaded = safe_load(compose) or {}
    services = loaded.get("services") or {}
    main = next(
        (
            s
            for s in services.values()
            if isinstance(s, dict) and "${APP_PORT}" in str(s.get("ports"))
        ),
        {},
    )
    web_port, web_target, web_scheme = web_endpoint(main, "${APP_PORT}")
    app = StoreApp(
        id=f"{repo_id}.{app_id}",
        repo_id=repo_id,
        app_id=app_id,
        kind=KIND_RUNTIPI,
        name=_text(config.get("name")) or app_id,
        version=_text(config.get("version")),
        package_version=_text(config.get("tipi_version")) or "0",
        # tipi_version goes up with each change of the app, as a revision
        has_revision=_text(config.get("tipi_version")).isdigit(),
        tagline=_text(config.get("short_desc")),
        description=description or _text(config.get("description")),
        categories=_texts(config.get("categories")),
        architectures=_texts(config.get("supported_architectures")),
        website=_link(config.get("website")),
        source=_link(config.get("source")),
        author=_text(config.get("author")),
        content_hash=_hash(config_text, compose),
        # the store's port, unless it is the HTTPS port of a linuxserver desktop
        # image (Uptime Kuma also listens on 3001, over HTTP)
        web_port=web_port
        if web_scheme == "https" and web_port
        else _port(config.get("port")),
        web_target=web_target,
        web_scheme=web_scheme,
        variables=variables,
        compose=compose,
    )
    return fill_info(app, loaded)


def _publish_main_port(compose: str) -> str:
    """Schema v2 compose files mark the web UI with `x-runtipi: {is_main,
    internal_port}` instead of a port; Runtipi publishes it on APP_PORT."""
    data = safe_load(compose) or {}
    changed = False
    for service in (data.get("services") or {}).values():
        meta = (isinstance(service, dict) and service.get("x-runtipi")) or {}
        if not (meta.get("is_main") and meta.get("internal_port")):
            continue

        ports = service.get("ports") or []
        if "${APP_PORT}" not in str(ports):
            service["ports"] = [f"${{APP_PORT}}:{meta['internal_port']}", *ports]
            changed = True

    if not changed:
        return compose

    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


# keys of a Runtipi docker-compose.json service that are compose keys as they are,
# or under another name
_DYNAMIC_SAME = (
    "image", "command", "entrypoint", "user", "hostname", "tty", "privileged",
    "devices", "pid", "ulimits", "sysctls", "logging", "dns", "restart",
)  # fmt: skip
_DYNAMIC_RENAMED = {
    "networkMode": "network_mode",
    "extraHosts": "extra_hosts",
    "workingDir": "working_dir",
    "shmSize": "shm_size",
    "stdinOpen": "stdin_open",
    "extraLabels": "labels",
    "capAdd": "cap_add",
    "capDrop": "cap_drop",
    "securityOpt": "security_opt",
    "readOnly": "read_only",
    "stopSignal": "stop_signal",
    "stopGracePeriod": "stop_grace_period",
    "dependsOn": "depends_on",
}


def runtipi_dynamic_to_compose(data: dict) -> dict:
    """A Runtipi docker-compose.json as a compose file, the way Runtipi converts it
    (convertLegacyToYaml). The web port is published from x-runtipi afterwards."""
    services = {}
    for item in data.get("services") or []:
        service: dict = {"restart": "unless-stopped"}
        for key, value in item.items():
            if key in _DYNAMIC_SAME or key in _DYNAMIC_RENAMED:
                service[_DYNAMIC_RENAMED.get(key, key)] = value

        if ports := [p for port in item.get("addPorts") or [] for p in _ports(port)]:
            service["ports"] = ports

        if env := item.get("environment"):
            pairs = (
                [(e["key"], e["value"]) for e in env]
                if isinstance(env, list)
                else env.items()
            )
            # compose takes no booleans: Runtipi writes them as text
            service["environment"] = {
                k: str(v).lower() if isinstance(v, bool) else v for k, v in pairs
            }

        if volumes := item.get("volumes"):
            service["volumes"] = [_volume(v) for v in volumes]

        for key, target in (("healthCheck", "healthcheck"), ("deploy", "deploy")):
            if item.get(key):
                service[target] = _snake_keys(item[key])

        meta = {
            "is_main": item.get("isMain"),
            "internal_port": item.get("internalPort"),
        }
        if meta := {k: v for k, v in meta.items() if v is not None}:
            service["x-runtipi"] = meta

        services[item["name"]] = service

    return {"services": services}


def _ports(port: dict) -> list[str]:
    """`addPorts` entry: one mapping per protocol, none means both."""
    mapping = f"{port['hostPort']}:{port['containerPort']}"
    if port.get("interface"):
        mapping = f"{port['interface']}:{mapping}"

    protocols = [p for p in ("tcp", "udp") if port.get(p)]
    return [f"{mapping}/{p}" for p in protocols] or [mapping]


def _volume(volume: dict) -> str:
    options = [
        option
        for option, on in (
            ("ro", volume.get("readOnly")),
            ("z", volume.get("shared")),
            ("Z", volume.get("private") and not volume.get("shared")),
            ((volume.get("bind") or {}).get("propagation"), True),
        )
        if on and option
    ]
    mapping = f"{volume['hostPath']}:{volume['containerPath']}"
    return f"{mapping}:{','.join(options)}" if options else mapping


def _snake_keys(value):
    """startPeriod is start_period, deviceIds is device_ids, at every level."""
    if isinstance(value, dict):
        return {
            re.sub(r"(?<!^)([A-Z])", r"_\1", k).lower(): _snake_keys(v)
            for k, v in value.items()
        }

    if isinstance(value, list):
        return [_snake_keys(v) for v in value]

    return value


def render_runtipi(app: StoreApp, project: str) -> dict:
    data = safe_load(app.compose or "") or {}
    data.pop("version", None)
    data["name"] = project
    for service in (data.get("services") or {}).values():
        if not isinstance(service, dict):
            continue

        networks = service.get("networks")
        if isinstance(networks, list):
            networks = [n for n in networks if n != "tipi_main_network"]
        elif isinstance(networks, dict):
            networks.pop("tipi_main_network", None)

        if networks:
            service["networks"] = networks
        else:
            service.pop("networks", None)

        labels = service.get("labels")
        if isinstance(labels, dict):
            service["labels"] = {
                k: v
                for k, v in labels.items()
                if not str(k).startswith(("traefik.", "runtipi."))
            }
            if not service["labels"]:
                service.pop("labels")

    networks = data.get("networks")
    if isinstance(networks, dict):
        networks.pop("tipi_main_network", None)
        if not networks:
            data.pop("networks")

    return data


# --- Docker Apps ---


def _info(data: dict) -> dict:
    info = data.get(DEFINITION_KEY) if isinstance(data, dict) else None
    return info if isinstance(info, dict) else {}


def fill_info(app: StoreApp, data: dict) -> StoreApp:
    """Fill what a store left empty from the app's `x-docker-apps` info."""
    info = _info(data)
    texts = {
        "tagline": _localized(info.get("tagline")),
        "description": _localized(info.get("description")),
        "tips": _localized(info.get("tips")),
        "author": _text(info.get("author")),
    }
    for name, value in texts.items():
        if value and not getattr(app, name):
            setattr(app, name, value)
            if other := _other_languages(info.get(name), value):
                app.translations[name] = other

    for name in ("icon", "website", "source"):
        if not getattr(app, name) and (link := _link(info.get(name))):
            setattr(app, name, link)

    if not app.categories:
        app.categories = _texts(info.get("category"))

    return app


def _variable_services(value) -> list[str] | None:
    """`service: worker` or `service: [worker, gpu]`; None: the whole app's."""
    items = value if isinstance(value, list) else [value]
    names = [str(item) for item in items if isinstance(item, (str, int))]
    return names or None


def _variables(value) -> list[StoreVariable]:
    return [
        StoreVariable(
            key=item["key"],
            label=_localized(item.get("label")) or item["key"],
            type=item.get("type") if item.get("type") in FIELD_TYPES else "text",
            default=_text(item.get("default")) or None,
            required=bool(item.get("required")),
            min=_int(item.get("min")),
            services=_variable_services(item.get("service")),
        )
        for item in (value if isinstance(value, list) else [])
        if isinstance(item, dict)
        and isinstance(item.get("key"), str)
        and _ENV_NAME.fullmatch(item["key"])
    ]


def parse_docker_apps_compose(
    text: str, repo_id: str, folder: str = ""
) -> StoreApp | None:
    """A compose file whose `x-docker-apps` holds the app info (a title). The app
    id is `id`, else the compose name, else the folder of the file."""
    data = safe_load(text) or {}
    compose = text
    if isinstance(data, dict) and (merged := resolve_extends(data)) is not data:
        # the rest reads each service as it is written
        data = merged
        compose = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)

    info = _info(data)
    services = data.get("services") if isinstance(data, dict) else None
    if not _localized(info.get("title")) or not isinstance(services, dict):
        return None

    if not services:
        return None

    app_id = safe_id(
        _text(info.get("id"))
        or _text(data.get("name"))
        or folder
        or str(next(iter(services)))
    )
    # a main service the app names wrong is no main service
    main_name = name if (name := _text(info.get("main"))) in services else None
    main = services.get(main_name) or next(iter(services.values()))
    main = main if isinstance(main, dict) else {}
    version = _text(info.get("version")) or split_image(_text(main.get("image")))[1]
    # a whole number; anything else is no revision
    revision = _text(info.get("revision")).strip()
    revision = revision if revision.isdigit() else ""
    # `port` is the default of APP_PORT (`${APP_PORT}:80`), or a port the app
    # publishes as it is (`8080:80`)
    port = _text(info.get("port")).strip()
    scheme = _text(info.get("scheme")).lower()
    web_port, web_target, web_scheme = web_endpoint(main, "${APP_PORT}", scheme)
    if web_target is None:
        web_port, web_target, web_scheme = web_endpoint(main, port, scheme)

    app = StoreApp(
        id=f"{repo_id}.{app_id}",
        repo_id=repo_id,
        app_id=app_id,
        kind=KIND_DOCKER_APPS,
        name=_localized(info.get("title")),
        version=version or "",
        # `revision` goes up with each change of the package; an older store
        # numbers its packages with `version`
        package_version=revision or _text(info.get("version")) or _hash(text),
        has_revision=bool(revision),
        tagline=_localized(info.get("tagline")),
        description=_localized(info.get("description")),
        tips=_localized(info.get("tips")),
        icon=_link(info.get("icon")),
        categories=_texts(info.get("category")),
        architectures=_texts(info.get("architectures")),
        website=_link(info.get("website")),
        source=_link(info.get("source")),
        author=_text(info.get("author")),
        release_notes=_localized(info.get("release_notes")) or None,
        release_url=_link(info.get("release_url")),
        content_hash=_hash(text),
        main_service=main_name,
        web_port=web_port or _port(info.get("port")),
        web_path=_web_path(info.get("path")),
        web_target=web_target,
        web_scheme=web_scheme,
        variables=_variables(info.get("variables")),
        compose=compose,
    )
    app.translations = _app_translations(
        app,
        {
            "name": info.get("title"),
            **{name: info.get(name) for name in TRANSLATED if name != "name"},
        },
    )
    return app


def render_docker_apps(app: StoreApp, project: str) -> dict:
    data = safe_load(app.compose or "") or {}
    data["name"] = project
    return data


# --- parsers: one per store format, all give StoreApps ---


class StoreParser:
    """Reads one store format from a repository archive and renders its apps."""

    kind: str
    # file names read from the archive
    files: tuple[str, ...] = ("docker-compose.yml", "docker-compose.yaml")
    # the store's own file at the top of the repository, first found wins
    info_files: tuple[str, ...] = ()

    def keeps(self, parts: list[str]) -> bool:
        """Other files of the archive to read (Runtipi data files)."""
        return False

    def parse(
        self, files: dict[str, str], repo_id: str, raw_url: str | None
    ) -> list[StoreApp]:
        raise NotImplementedError

    def render(
        self,
        app: StoreApp,
        project: str,
        data_dir: str,
        data_root: str,
        values: dict[str, str],
        own_data_folder: bool,
    ) -> tuple[dict, dict[str, str]]:
        """(compose data, variables of the store) for an install."""
        raise NotImplementedError

    def _each_compose(
        self, files: dict[str, str], parse, repo_id: str, with_path: bool = False
    ):
        # one compose file per folder, the first of `self.files`: compose.yaml next
        # to an old docker-compose.yml would otherwise give the app twice
        chosen: dict[str, str] = {}
        for path in sorted(
            (p for p in files if p.rsplit("/", 1)[-1] in self.files),
            key=lambda p: self.files.index(p.rsplit("/", 1)[-1]),
        ):
            chosen.setdefault(path.rsplit("/", 1)[0] if "/" in path else "", path)

        apps = []
        ids: set[str] = set()
        for path in sorted(chosen.values()):
            try:
                app = (
                    parse(files[path], repo_id, path)
                    if with_path
                    else parse(files[path], repo_id)
                )
            except Exception as err:  # noqa: BLE001
                # one broken app is left out, the rest of the store loads
                _LOGGER.debug("App %s left out: %s", path, err)
                continue

            if not app:
                continue

            if app.id in ids:
                _LOGGER.warning("App %s left out: its id %s is taken", path, app.id)
                continue

            ids.add(app.id)
            apps.append(app)

        return apps


class CasaOSParser(StoreParser):
    kind = KIND_CASAOS
    info_files = ("store-config.json",)

    def parse(self, files, repo_id, raw_url):
        return self._each_compose(files, parse_casaos_compose, repo_id)

    def render(self, app, project, data_dir, data_root, values, own_data_folder):
        data = render_casaos(app, project, data_dir, data_root, own_data_folder)
        if port := values.get("APP_PORT"):
            publish_web_port(data, app, str(port))

        return data, {"AppID": project}


class RuntipiParser(StoreParser):
    kind = KIND_RUNTIPI
    files = (
        "config.json",
        "docker-compose.yml",
        "docker-compose.json",
        "description.md",
    )

    def keeps(self, parts):
        # apps/<id>/data/... is copied to the app's data folder; a path that could
        # leave it (data//etc, data/../x) is left out
        return (
            parts[2:3] == ["data"]
            and len(parts) > 3
            and all(p not in ("", ".", "..") for p in parts[3:])
        )

    def parse(self, files, repo_id, raw_url):
        apps = []
        folders = {p.rsplit("/", 1)[0] for p in files if p.endswith("/config.json")}
        for folder in sorted(folders):
            try:
                app = parse_runtipi(
                    files[f"{folder}/config.json"],
                    files.get(f"{folder}/docker-compose.yml"),
                    files.get(f"{folder}/docker-compose.json"),
                    repo_id,
                    description=files.get(f"{folder}/metadata/description.md", ""),
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("App %s left out: %s", folder, err)
                continue

            if app:
                data = f"{folder}/data/"
                app.files = {
                    p[len(data) :]: text
                    for p, text in files.items()
                    if p.startswith(data)
                }
                if raw_url:
                    app.icon = f"{raw_url}/{folder}/metadata/logo.jpg"

                apps.append(app)

        return apps

    def render(self, app, project, data_dir, data_root, values, own_data_folder):
        return render_runtipi(app, project), {
            "APP_DATA_DIR": data_dir,
            "ROOT_FOLDER_HOST": data_root,
            "APP_PORT": str(values.get("APP_PORT") or app.web_port or ""),
            "APP_DOMAIN": values.get("APP_DOMAIN") or "localhost",
            "LOCAL_DOMAIN": values.get("LOCAL_DOMAIN") or "local",
            "APP_PROTOCOL": "http",
            "APP_EXPOSED": "false",
        }


class DockerAppsParser(StoreParser):
    """Plain compose files with the app info in `x-docker-apps`. They use
    ${APP_DATA_DIR} for their data and ${APP_PORT} for the web port."""

    kind = KIND_DOCKER_APPS
    files = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
    info_files = ("repository.yaml", "repository.yml", "store-config.json")

    def parse(self, files, repo_id, raw_url):
        # apps of a store share service names (app, db): the folder names an app
        return self._each_compose(
            files,
            lambda text, repo, path: parse_docker_apps_compose(
                text, repo, path.rsplit("/", 2)[-2] if path.count("/") else ""
            ),
            repo_id,
            with_path=True,
        )

    def render(self, app, project, data_dir, data_root, values, own_data_folder):
        return render_docker_apps(app, project), {
            "APP_DATA_DIR": data_dir,
            "APP_PORT": str(values.get("APP_PORT") or app.web_port or ""),
        }


PARSERS: dict[str, StoreParser] = {
    p.kind: p for p in (CasaOSParser(), RuntipiParser(), DockerAppsParser())
}


# --- render ---


def render_files(app: StoreApp, env: dict[str, str]) -> dict[str, str]:
    """The data files of an app (path in the data folder: text), as Runtipi writes
    them: a .template file gets the {{VAR}} values and loses its suffix."""
    return {
        path.removesuffix(".template"): (
            _TEMPLATE_VAR.sub(lambda m: env.get(m[1], ""), text)
            if path.endswith(".template")
            else text
        )
        for path, text in app.files.items()
    }


def generate_secret(length: int = 32) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(max(length, 16)))


def render_app(
    app: StoreApp,
    project: str,
    data_dir: str,
    data_root: str,
    values: dict[str, str],
    defaults: dict[str, str],
    rename_containers: bool = True,
    own_data_folder: bool = True,
) -> tuple[str, dict[str, str]]:
    """Return (compose text, env values) for an install or package update.

    `rename_containers` is off for package updates of apps installed before fixed
    container names were renamed, so their containers keep their names;
    `own_data_folder` likewise for CasaOS apps installed before their named data
    folder was their own (see render_casaos).
    """
    data, store_env = PARSERS[app.kind].render(
        app, project, data_dir, data_root, values, own_data_folder
    )
    env = {**defaults, **store_env}
    if rename_containers and project not in (app.app_id, safe_id(app.name)):
        _rename_containers(data, app.app_id, project)

    _drop_desktop_http_port(data)
    for variable in app.variables:
        value = values.get(variable.key)
        if value is None:
            value = (
                generate_secret(variable.min or 32)
                if variable.type == "random"
                else variable.default or ""
            )

        env[variable.key] = str(value)

    for key, value in values.items():
        env.setdefault(key, str(value))

    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True), env


def _rename_containers(data: dict, app_id: str, project: str) -> None:
    """Fixed container names of an app installed under another name, so they don't
    clash with a container that already has that name. The old name stays an alias
    in the app's networks, as the services may reach each other by it
    (DB_HOST=app-db).
    """
    for service in (data.get("services") or {}).values():
        old = isinstance(service, dict) and service.get("container_name")
        if not old:
            continue

        # immich-db becomes photos-db; dbgate of the app db becomes photos-dbgate
        service["container_name"] = (
            project + old[len(app_id) :]
            if old == app_id or old.startswith(f"{app_id}-")
            else f"{project}-{old}"
        )
        if service.get("network_mode"):
            continue

        networks = service.get("networks") or ["default"]
        if isinstance(networks, list):
            networks = dict.fromkeys(networks)

        service["networks"] = {
            name: {**(spec or {}), "aliases": [*(spec or {}).get("aliases", []), old]}
            for name, spec in networks.items()
        }


def _drop_desktop_http_port(data: dict) -> None:
    """Don't publish the HTTP port of linuxserver.io desktop images.

    It only shows an error that HTTPS is needed, and it often clashes with other
    apps on 3000; the web UI is the HTTPS port 3001.
    """
    for service in (data.get("services") or {}).values():
        if not isinstance(service, dict):
            continue

        targets = [t for _, t in _port_pairs(service)]
        image = str(service.get("image") or "")
        if image.startswith(LINUXSERVER_IMAGES) and {"3000", "3001"} <= set(targets):
            service["ports"] = [
                port
                for port, target in zip(service["ports"], targets, strict=True)
                if target != "3000"
            ]


def publish_web_port(data: dict, app: StoreApp, port: str) -> None:
    """Publish the web UI on another host port (CasaOS ports are fixed in compose)."""
    service = (data.get("services") or {}).get(app.main_service) or {}
    old = str(app.web_port)
    for index, mapping in enumerate(service.get("ports") or []):
        if isinstance(mapping, dict):
            if str(mapping.get("published")) == old:
                mapping["published"] = port
        else:
            parts = str(mapping).split(":")
            if len(parts) >= 2 and parts[-2] == old:
                parts[-2] = port
                service["ports"][index] = ":".join(parts)


def check_env(env: dict[str, str]) -> None:
    """ValueError for a name or value that would not stay one line of .env: a line
    break would add variables of its own."""
    for key, value in env.items():
        if not isinstance(key, str) or not _ENV_NAME.fullmatch(key):
            raise ValueError(f"'{key}' is not a variable name")

        for char, words in (("\n", "line break"), ("\r", "line break"), ("\0", "NUL")):
            if char in str(value):
                raise ValueError(f"the value of {key} can't contain a {words}")


def format_env(env: dict[str, str]) -> str:
    """A .env file; values with special characters are quoted the dotenv way."""
    check_env(env)
    lines = ["# Generated by Docker Apps for Home Assistant"]
    for key, value in env.items():
        value = str(value)
        if "'" in value:
            # docker compose expands $VAR in double quotes; $$ is a plain $
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            value = '"' + escaped.replace("$", "$$") + '"'
        # whitespace too: a tab at the end is stripped, before # it starts a comment
        elif any(c in '#"$' or c.isspace() for c in value):
            value = f"'{value}'"

        lines.append(f"{key}={value}")

    return "\n".join(lines) + "\n"


def published_ports(compose_text: str) -> set[int]:
    services = (safe_load(compose_text) or {}).get("services") or {}
    return {
        int(published)
        for service in services.values()
        for published, _ in _port_pairs(service or {})
        if published.isdigit()
    }


# --- archives ---


def parse_archive(
    raw: bytes | bytearray, kind: str, repo_id: str, raw_url: str | None = None
) -> list[StoreApp]:
    """Read a repository archive (tar.gz or zip) and return its apps.

    `raw_url` is the base for files in the repository (Runtipi app logos).
    """
    return read_archive(raw, kind, repo_id, raw_url)[0]


def read_archive(
    raw: bytes | bytearray, kind: str, repo_id: str, raw_url: str | None = None
) -> tuple[list[StoreApp], StoreInfo | None]:
    """The apps of a repository archive, and what the repository says about itself."""
    parser = PARSERS[kind]
    files = _read_archive(raw, parser)
    info = None
    for name in parser.info_files:
        if name in files:
            try:
                info = parse_store_info(files.pop(name))
            except (ValueError, yaml.YAMLError) as err:
                _LOGGER.debug("%s of %s left out: %s", name, repo_id, err)

            if info:
                break

    return parser.parse(files, repo_id, raw_url), info


_MAX_FILE = 512 * 1024
# a repository is refused beyond these (Runtipi, the biggest, keeps ~2700 files)
MAX_FILES = 20_000
MAX_TEXT = 100 * 1024 * 1024
MAX_UNPACKED = 2 * 1024 * 1024 * 1024


class ArchiveTooBig(ValueError):
    """A repository archive beyond the limits: refused, not read on."""


def _read_archive(raw: bytes | bytearray, parser: StoreParser) -> dict[str, str]:
    files: dict[str, str] = {}
    kept = 0  # bytes of text kept

    def add(name: str, read: Callable[[], bytes | None]) -> None:
        nonlocal kept
        path = _strip_root(name)
        parts = path.split("/")
        data = parser.keeps(parts)
        # the store's own file only at the top: an app may have one of its own
        info = len(parts) == 1 and path in parser.info_files
        if parts[-1] not in parser.files and not data and not info:
            return

        if len(files) >= MAX_FILES:
            raise ArchiveTooBig(f"repository is too big: more than {MAX_FILES} files")

        try:
            files[path] = (read() or b"").decode(
                "utf-8", "strict" if data else "replace"
            )
        except UnicodeDecodeError:
            return  # a binary data file: left out

        kept += len(files[path])
        if kept > MAX_TEXT:
            raise ArchiveTooBig(
                f"repository is too big: more than {MAX_TEXT // 2**20} MB of files"
            )

    def unpacked(size: int) -> None:
        if size > MAX_UNPACKED:
            raise ArchiveTooBig(
                f"repository is too big: more than {MAX_UNPACKED // 2**30} GB unpacked"
            )

    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            unpacked(sum(info.file_size for info in infos))
            for info in infos:
                if not info.is_dir() and info.file_size <= _MAX_FILE:
                    add(info.filename, lambda info=info: archive.read(info))

        return files

    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
        for member in archive:
            # stops a small archive of endless filler before it is all unpacked
            unpacked(member.offset_data + member.size)
            if member.isfile() and member.size <= _MAX_FILE:
                add(
                    member.name,
                    lambda m=member: (f := archive.extractfile(m)) and f.read(),
                )

    return files


def _strip_root(path: str) -> str:
    """Drop the archive's top folder (`repo-main/`)."""
    return path.split("/", 1)[1] if "/" in path else path
