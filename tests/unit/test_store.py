# cspell:words appstore Baïkal gtstef icewhale immichadmin kodi riscv
# cspell:words fauth Eine Verwalten Ihrer Konten aplicativo gerenciar suas contas
# cspell:words webbasierter Уики requarks Farbe

import io
import json
import tarfile

import pytest
import yaml

from custom_components.docker_apps import _store as store_module
from custom_components.docker_apps._compose import load_yaml
from custom_components.docker_apps._i18n import pick_translation
from custom_components.docker_apps._store import (
    KIND_CASAOS,
    KIND_DOCKER_APPS,
    KIND_RUNTIPI,
    ArchiveTooBig,
    StoreApp,
    archive_url,
    compare_releases,
    format_env,
    parse_archive,
    parse_casaos_compose,
    parse_docker_apps_compose,
    parse_runtipi,
    published_ports,
    render_app,
    render_files,
    runtipi_dynamic_to_compose,
    safe_id,
    service_notes,
)
from custom_components.docker_apps._yaml import YamlTooBig, safe_load

CASAOS = """
name: jellyfin
services:
  jellyfin:
    image: linuxserver/jellyfin:12.2ubu2604-ls53
    environment:
      PUID: $PUID
      TZ: $TZ
    ports:
      - target: 8096
        published: "8097"
        protocol: tcp
    volumes:
      - type: bind
        source: /DATA/AppData/$AppID/config
        target: /config
      - type: bind
        source: /DATA/Media
        target: /Media
    x-casaos:
      envs: []
x-casaos:
  id: org.icewhale.jellyfin
  architectures: [amd64, arm64]
  main: jellyfin
  category: Media
  title:
    en_US: Jellyfin
  tagline:
    en_US: The personal Media System
  port_map: "8097"
  index: /
  version: "12.2.0"
  release_notes:
    en_US: Bug fixes
"""

TIPI_CONFIG = json.dumps(
    {
        "name": "Immich",
        "id": "immich",
        "available": True,
        "port": 8128,
        "tipi_version": 240,
        "version": "v3.3.5",
        "categories": ["photography"],
        "short_desc": "Photos",
        "form_fields": [
            {
                "type": "random",
                "label": "DB_PASSWORD",
                "min": 32,
                "env_variable": "DB_PASSWORD",
            },
            {
                "type": "text",
                "label": "Name",
                "env_variable": "NAME",
                "default": "home",
            },
        ],
        "supported_architectures": ["arm64", "amd64"],
    }
)
TIPI_COMPOSE = """
version: '3.7'
services:
  immich:
    image: ghcr.io/immich-app/immich-server:v3.3.5
    ports:
      - ${APP_PORT}:2283
    volumes:
      - ${APP_DATA_DIR}/data/upload:/data
    networks:
      - tipi_main_network
    labels:
      traefik.enable: true
      runtipi.managed: true
networks:
  tipi_main_network:
    name: runtipi_tipi_main_network
    external: true
"""


def test__parse_casaos_compose():
    app = parse_casaos_compose(CASAOS, "repo")
    assert app.id == "repo.org-icewhale-jellyfin"
    assert app.name == "Jellyfin"
    assert app.version == "12.2.0"
    assert app.web_port == 8097
    assert app.supports("aarch64")
    assert not app.supports("riscv64")
    assert app.release_notes == "Bug fixes"
    assert app.tips == ""


def test__parse_casaos_compose_reads_tips_in_lowercase_locales():
    data = yaml.safe_load(CASAOS)
    data["x-casaos"]["tips"] = {"before_install": {"en_us": "Log in as admin"}}
    data["x-casaos"]["description"] = {"zh_cn": "x", "en_us": "Media server"}
    data["x-casaos"]["developer"] = "Jellyfin"
    data["x-casaos"]["author"] = "IceWhale"
    app = parse_casaos_compose(yaml.safe_dump(data), "repo")
    assert app.tips == "Log in as admin"
    assert app.description == "Media server"
    assert app.author == "Jellyfin"


DOCKER_APPS = """
name: speaker
x-docker-apps:
  title: Bluetooth Speaker
  tagline: Phones play to your server
  version: "1.2"
  main: speaker
  port: "8780"
  icon: https://example.com/icon.png
  variables:
    - key: BT_NAME
      label: Name phones show
      default: Speaker
    - key: "bad name"
services:
  speaker:
    image: ghcr.io/x/speaker:1.2
    ports: ["8780:8780"]
    volumes: ["${APP_DATA_DIR}/data:/data"]
"""


def test__docker_apps_parser_reads_the_app_info():
    app = parse_docker_apps_compose(DOCKER_APPS, "repo")
    assert (app.id, app.name, app.version, app.kind) == (
        "repo.speaker",
        "Bluetooth Speaker",
        "1.2",
        "docker_apps",
    )
    assert (app.web_port, app.web_target) == (8780, 8780)
    assert [v.key for v in app.variables] == ["BT_NAME"]
    compose, env = render_app(app, "music", "/data/music", "/data", {}, {})
    data = yaml.safe_load(compose)
    assert data["name"] == "music"
    # the definition stays in the installed compose file
    assert data["x-docker-apps"]["title"] == "Bluetooth Speaker"
    assert env["APP_DATA_DIR"] == "/data/music"
    assert env["BT_NAME"] == "Speaker"
    # without a title it is no Docker Apps app
    assert parse_docker_apps_compose("services: {a: {image: a}}", "repo") is None


def test__docker_apps_revision_numbers_the_packages():
    app = parse_docker_apps_compose(DOCKER_APPS, "repo")
    assert (app.package_version, app.has_revision) == ("1.2", False)
    text = DOCKER_APPS.replace(
        '  version: "1.2"\n', '  version: "1.2"\n  revision: 3\n'
    )
    app = parse_docker_apps_compose(text, "repo")
    assert (app.version, app.package_version, app.has_revision) == ("1.2", "3", True)
    # a revision that is no whole number is none
    app = parse_docker_apps_compose(text.replace("revision: 3", "revision: x"), "repo")
    assert (app.package_version, app.has_revision) == ("1.2", False)


# store (version, package, revision?), installed (package, hash, version, revision?)
NEWER = [
    # a store with revisions
    (("v1.10.1", "2", True), ("1", "old", "v1.10.1", True), True),
    (("v1.10.1", "2", True), ("2", "old", "v1.10.1", True), False),
    (("v1.10.2", "2", True), ("2", "old", "v1.10.1", True), True),
    # never an older version, whatever the revision
    (("v1.10.0", "9", True), ("1", "old", "v1.10.1", True), False),
    # 2.1 is 2.1.0: 2.0.9 is older
    (("2.0.9", "2", True), ("1", "old", "2.1", True), False),
    (("2.1.1", "2", True), ("1", "old", "2.1", True), True),
    # installed before the store had revisions (a hash): that was revision 1
    (("v1.10.1", "1", True), ("sha256:2a99", "old", "v1.10.1", False), False),
    (("v1.10.1", "2", True), ("sha256:2a99", "old", "v1.10.1", False), True),
    # ... also recorded in another form (the image tag 2.1.4-alpine)
    (("2.1.4", "1", True), ("sha256:2a99", "old", "2.1.4-alpine", False), False),
    (("2.1.4", "2", True), ("sha256:2a99", "old", "2.1.4-alpine", False), True),
    (("2.1.5", "1", True), ("sha256:2a99", "old", "2.1.4-alpine", False), True),
    # ... or with the version as its package number
    (("1.2", "1", True), ("1.2", "old", "1.2", False), False),
    (("1.2", "2", True), ("1.2", "old", "1.2", False), True),
    # ... at a version that can't be compared: its file decides
    (
        ("v3.4.1", "1", True),
        ("sha256:2a99", "old", "${IMMICH_VERSION:-release}", False),
        True,
    ),
    (("v3.4.1", "1", True), ("sha256:2a99", "new", None, False), False),
    # a store without revisions (CasaOS): the version, then the file
    (("0.4.0", "0.4.0", False), ("0.4.4", "old", "0.4.4", False), False),
    (("0.4.0", "0.4.0", False), ("0.3.9", "old", "0.3.9", False), True),
    (("0.4.0", "0.4.0", False), ("0.4.0", "old", "0.4.0", False), True),
    (("0.4.0", "0.4.0", False), ("0.4.0", "new", "0.4.0", False), False),
]


@pytest.mark.parametrize(("store", "installed", "newer"), NEWER)
def test__is_newer_than(store, installed, newer):
    version, package, has_revision = store
    app = StoreApp(
        "r/a",
        "r",
        "a",
        KIND_DOCKER_APPS,
        "A",
        version,
        package,
        content_hash="new",
        has_revision=has_revision,
    )
    assert app.is_newer_than(*installed) is newer


@pytest.mark.parametrize(
    ("a", "b", "order"),
    [
        ("v3.4.1", "3.4.1-rknn", 0),
        ("2.1", "2.1.0", 0),
        ("2.0.9", "2.1", -1),
        ("12.4.20261102", "12.4.20261026-211555", 1),
        ("3.1.0.5800", "3.1.0.5799-ls171", 1),
        ("latest", "1.0", None),
        (None, "1.0", None),
    ],
)
def test__compare_releases(a, b, order):
    assert compare_releases(a, b) == order


def test__store_info_fills_gaps_from_x_docker_apps():
    data = yaml.safe_load(CASAOS)
    data["x-docker-apps"] = {"tips": "Pair from the web UI", "tagline": "ignored"}
    app = parse_casaos_compose(yaml.safe_dump(data), "repo")
    assert app.tips == "Pair from the web UI"
    assert app.tagline == "The personal Media System"  # the store's own wins


def test__parse_archive_uses_the_parser_of_the_kind():
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for path, text in (
            ("store-main/Apps/speaker/compose.yaml", DOCKER_APPS),
            ("store-main/Apps/speaker/README.md", "not read"),
        ):
            info = tarfile.TarInfo(path)
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))

    apps = parse_archive(raw.getvalue(), "docker_apps", "repo")
    assert [a.name for a in apps] == ["Bluetooth Speaker"]


def test__docker_apps_without_a_name_are_named_by_their_folder():
    text = "x-docker-apps: {title: A}\nservices: {app: {image: a}}\n"
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for folder in ("one", "two"):
            data = text.encode()
            info = tarfile.TarInfo(f"store-main/Apps/{folder}/compose.yaml")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

    apps = parse_archive(raw.getvalue(), "docker_apps", "repo")
    assert sorted(a.app_id for a in apps) == ["one", "two"]


def test__one_compose_file_per_folder_and_one_app_per_id():
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for path, title in (
            ("store-main/Apps/one/docker-compose.yml", "Old"),
            ("store-main/Apps/one/compose.yaml", "New"),
            ("store-main/Apps/two/compose.yaml", "Same id"),
        ):
            # two names the same id as one
            extra = "  id: one\n" if title == "Same id" else ""
            data = f"x-docker-apps:\n  title: {title}\n{extra}services: {{app: {{image: a}}}}\n".encode()
            info = tarfile.TarInfo(path)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

    apps = parse_archive(raw.getvalue(), "docker_apps", "repo")
    assert [a.name for a in apps] == ["New"]


def test__service_notes_lists_descriptions_of_variables_ports_and_folders():
    data = yaml.safe_load(CASAOS)
    data["services"]["jellyfin"]["x-casaos"] = {
        "envs": [
            {"container": "TZ", "description": {"en_us": "Time zone"}},
            {"container": "PUID"},  # no description: left out
            "bad",
        ],
        "ports": [{"container": "8096", "description": {"en_us": "Web UI"}}],
        "volumes": [{"container": "/config", "description": "Settings"}],
    }
    data["services"]["db"] = {
        "image": "postgres:16",
        "x-docker-apps": {"description": "Holds the catalog"},
    }
    notes = service_notes(yaml.safe_dump(data, sort_keys=False))
    assert notes == [
        {
            "name": "jellyfin",
            "image": "linuxserver/jellyfin:12.2ubu2604-ls53",
            "description": "",
            "optional": False,
            "enabled": True,
            "envs": [{"name": "TZ", "description": "Time zone"}],
            "ports": [{"name": "8096", "description": "Web UI"}],
            "volumes": [{"name": "/config", "description": "Settings"}],
        },
        {
            "name": "db",
            "image": "postgres:16",
            "description": "Holds the catalog",
            "optional": False,
            "enabled": True,
            "envs": [],
            "ports": [],
            "volumes": [],
        },
    ]
    assert service_notes(None) == []
    assert service_notes("services: [") == []


def test__render_casaos_maps_data_folders_and_drops_metadata():
    app = parse_casaos_compose(CASAOS, "repo")
    compose, env = render_app(
        app,
        "jellyfin",
        "/data/jellyfin",
        "/data",
        {},
        {"TZ": "UTC", "PUID": "1000", "PGID": "1000"},
    )
    data = yaml.safe_load(compose)
    assert "x-casaos" not in data
    assert "x-casaos" not in data["services"]["jellyfin"]
    sources = [v["source"] for v in data["services"]["jellyfin"]["volumes"]]
    assert sources == ["/data/jellyfin/config", "/data/Media"]
    assert env["AppID"] == "jellyfin"
    assert published_ports(compose) == {8097}


def test__parse_runtipi_and_render():
    app = parse_runtipi(TIPI_CONFIG, TIPI_COMPOSE, None, "tipi")
    assert app.package_version == "240"
    assert app.is_newer_than("239", None)
    assert not app.is_newer_than("240", None)
    assert not app.is_newer_than("241", None)
    # tipi_version is the revision: a file changed without it is no update,
    # for installs recorded with or without the revision flag
    assert app.has_revision
    assert not app.is_newer_than("240", "sha256:other", "v3.3.5")
    assert not app.is_newer_than("240", "sha256:other", "v3.3.5", True)
    assert app.is_newer_than("239", "sha256:other", "v3.3.5")
    assert app.is_newer_than("239", "sha256:other", "v3.3.5", True)
    # never an older app version, whatever the number
    assert not app.is_newer_than("200", None, "v3.4.0")
    compose, env = render_app(app, "immich", "/data/immich", "/data", {}, {"TZ": "UTC"})
    data = yaml.safe_load(compose)
    assert "networks" not in data
    assert "networks" not in data["services"]["immich"]
    assert "labels" not in data["services"]["immich"]
    assert env["APP_DATA_DIR"] == "/data/immich"
    assert env["APP_PORT"] == "8128"
    assert len(env["DB_PASSWORD"]) >= 32
    assert env["NAME"] == "home"


def test__store_image_version_older_than_installed_is_not_an_update():
    # no version in x-docker-apps: the package version is a hash of the compose
    app = StoreApp(
        "r/a",
        "r",
        "a",
        KIND_DOCKER_APPS,
        "A",
        "0.4.0",
        "sha256:1f00",
        content_hash="sha256:1f00",
    )
    assert not app.is_newer_than("sha256:2a99", "sha256:2a99", "0.4.4")
    assert app.is_newer_than("sha256:2a99", "sha256:2a99", "0.3.9")
    # same version, changed package
    assert app.is_newer_than("sha256:2a99", "sha256:2a99", "0.4.0")
    assert not app.is_newer_than("sha256:1f00", "sha256:1f00", "0.4.0")


def test__render_under_another_name_renames_fixed_containers():
    data = yaml.safe_load(TIPI_COMPOSE)
    data["services"]["immich"]["container_name"] = "immich"
    data["services"]["db"] = {"image": "postgres:16", "container_name": "db-of-immich"}
    data["services"]["ml"] = {"image": "ml:1", "container_name": "immich-ml"}
    data["services"]["admin"] = {"image": "a:1", "container_name": "immichadmin"}
    app = parse_runtipi(TIPI_CONFIG, yaml.safe_dump(data), None, "tipi")

    default = yaml.safe_load(render_app(app, "immich", "/d", "/", {}, {})[0])
    assert default["services"]["immich"]["container_name"] == "immich"

    services = yaml.safe_load(render_app(app, "photos", "/d", "/", {}, {})[0])[
        "services"
    ]
    assert services["immich"]["container_name"] == "photos"
    assert services["immich"]["networks"] == {"default": {"aliases": ["immich"]}}
    assert services["db"]["container_name"] == "photos-db-of-immich"
    assert services["db"]["networks"] == {"default": {"aliases": ["db-of-immich"]}}
    assert services["ml"]["container_name"] == "photos-ml"
    assert services["admin"]["container_name"] == "photos-immichadmin"

    # a package update of an app installed before the rename keeps the names
    kept = render_app(app, "photos", "/d", "/", {}, {}, rename_containers=False)[0]
    assert yaml.safe_load(kept)["services"]["db"]["container_name"] == "db-of-immich"


def test__render_keeps_stored_secrets():
    app = parse_runtipi(TIPI_CONFIG, TIPI_COMPOSE, None, "tipi")
    _, env = render_app(app, "immich", "/d", "/", {"DB_PASSWORD": "kept"}, {})
    assert env["DB_PASSWORD"] == "kept"


DYNAMIC = {
    "schemaVersion": 2,
    "services": [
        {
            "name": "jellyfin",
            "image": "lscr.io/linuxserver/jellyfin:1",
            "isMain": True,
            "internalPort": 8096,
            "environment": [
                {"key": "TZ", "value": "${TZ}"},
                {"key": "DEBUG", "value": False},
            ],
            "volumes": [
                {"hostPath": "${APP_DATA_DIR}/config", "containerPath": "/config"},
                {"hostPath": "/media", "containerPath": "/media", "readOnly": True},
            ],
            "addPorts": [
                {"hostPort": 7359, "containerPort": 7359, "udp": True},
                {"hostPort": 1900, "containerPort": 1900, "tcp": True, "udp": True},
            ],
            "extraLabels": {"a": "b"},
            "stopGracePeriod": "30s",
            "healthCheck": {"test": "curl -f localhost", "startPeriod": "10s"},
            "deploy": {
                "resources": {
                    "reservations": {
                        "devices": [{"capabilities": ["gpu"], "deviceIds": ["0"]}]
                    }
                }
            },
        }
    ],
}


def test__runtipi_dynamic_compose():
    service = runtipi_dynamic_to_compose(DYNAMIC)["services"]["jellyfin"]
    assert service["image"] == "lscr.io/linuxserver/jellyfin:1"
    assert service["restart"] == "unless-stopped"
    assert service["environment"] == {"TZ": "${TZ}", "DEBUG": "false"}
    assert service["volumes"] == ["${APP_DATA_DIR}/config:/config", "/media:/media:ro"]
    assert service["ports"] == ["7359:7359/udp", "1900:1900/tcp", "1900:1900/udp"]
    assert service["labels"] == {"a": "b"}
    assert service["stop_grace_period"] == "30s"
    assert service["healthcheck"] == {
        "test": "curl -f localhost",
        "start_period": "10s",
    }
    device = service["deploy"]["resources"]["reservations"]["devices"][0]
    assert device["device_ids"] == ["0"]
    assert service["x-runtipi"] == {"is_main": True, "internal_port": 8096}


def test__runtipi_uses_the_json_unless_the_yml_is_the_new_format():
    old_yml = "services:\n  jellyfin:\n    image: lscr.io/linuxserver/jellyfin:0\n"
    app = parse_runtipi(TIPI_CONFIG, old_yml, json.dumps(DYNAMIC), "tipi")
    service = yaml.safe_load(app.compose)["services"]["jellyfin"]
    assert service["image"] == "lscr.io/linuxserver/jellyfin:1"
    assert service["ports"][0] == "${APP_PORT}:8096"  # the web port, published
    assert app.web_target == 8096

    new_yml = "x-runtipi:\n  schema_version: 2\n" + old_yml
    app = parse_runtipi(TIPI_CONFIG, new_yml, json.dumps(DYNAMIC), "tipi")
    image = yaml.safe_load(app.compose)["services"]["jellyfin"]["image"]
    assert image == "lscr.io/linuxserver/jellyfin:0"


def _tar(files: dict[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, content in files.items():
            raw = content if isinstance(content, bytes) else content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))

    return buffer.getvalue()


def test__parse_archive_casaos_and_runtipi():
    casaos = _tar(
        {
            "store-main/Apps/Jellyfin/docker-compose.yml": CASAOS,
            "store-main/Apps/Jellyfin/icon.png": "x",
        }
    )
    assert [a.name for a in parse_archive(casaos, KIND_CASAOS, "r")] == ["Jellyfin"]

    tipi = _tar(
        {
            "appstore-master/apps/immich/config.json": TIPI_CONFIG,
            "appstore-master/apps/immich/docker-compose.yml": TIPI_COMPOSE,
            "appstore-master/apps/immich/metadata/description.md": "# Immich",
        }
    )
    apps = parse_archive(tipi, KIND_RUNTIPI, "r", "https://raw.example/o/r/HEAD")
    assert apps[0].name == "Immich"
    assert apps[0].description == "# Immich"
    assert apps[0].icon == "https://raw.example/o/r/HEAD/apps/immich/metadata/logo.jpg"


def test__runtipi_schema_v2_main_service_is_published_on_app_port():
    compose = """
x-runtipi:
  schema_version: 2
services:
  web:
    image: gtstef/filebrowser:2.0-stable
    x-runtipi:
      internal_port: 80
      is_main: true
  db:
    image: postgres:16
"""
    app = parse_runtipi(TIPI_CONFIG, compose, None, "tipi")
    services = yaml.safe_load(app.compose)["services"]
    assert services["web"]["ports"] == ["${APP_PORT}:80"]
    assert "ports" not in services["db"]
    assert app.web_target == 80


def test__runtipi_app_on_port_3001_over_http_keeps_its_port():
    # Uptime Kuma listens on 3001 like the HTTPS port of linuxserver images
    compose = """
services:
  uptime-kuma:
    image: louislam/uptime-kuma:2
    ports: ["${APP_PORT}:3001"]
"""
    app = parse_runtipi(TIPI_CONFIG, compose, None, "tipi")
    assert (app.web_port, app.web_target, app.web_scheme) == (
        json.loads(TIPI_CONFIG)["port"],
        3001,
        "http",
    )


def test__parse_archive_keeps_the_runtipi_data_folder():
    tipi = _tar(
        {
            "appstore-master/apps/immich/config.json": TIPI_CONFIG,
            "appstore-master/apps/immich/docker-compose.yml": TIPI_COMPOSE,
            "appstore-master/apps/immich/data/config.yaml": "server: {}\n",
            "appstore-master/apps/immich/data/conf/users.yml.template": "pw: {{ PW }}",
            "appstore-master/apps/immich/data/logo.png": b"\x89PNG\xff\xfe",
            # paths that would leave the data folder are left out
            "appstore-master/apps/immich/data//etc/evil": "x",
            "appstore-master/apps/immich/data/../evil": "x",
            "appstore-master/apps/immich/data/./evil": "x",
        }
    )
    app = parse_archive(tipi, KIND_RUNTIPI, "r")[0]
    assert app.files == {
        "config.yaml": "server: {}\n",
        "conf/users.yml.template": "pw: {{ PW }}",
    }
    assert render_files(app, {"PW": "secret"}) == {
        "config.yaml": "server: {}\n",
        "conf/users.yml": "pw: secret",
    }
    assert "files" not in app.as_dict(with_compose=False)


def test__store_app_roundtrip():
    app = parse_runtipi(TIPI_CONFIG, TIPI_COMPOSE, None, "tipi")
    assert StoreApp.from_dict(app.as_dict()) == app


def test__safe_id_turns_accents_into_plain_letters():
    assert safe_id("Baïkal") == "baikal"
    assert safe_id("Kodi Café") == "kodi-cafe"
    assert safe_id("日本") == "app"


def test__archive_url_and_env_format():
    assert archive_url("https://github.com/runtipi/runtipi-appstore") == (
        "https://codeload.github.com/runtipi/runtipi-appstore/tar.gz/HEAD"
    )
    assert format_env({"A": "1", "B": "x y"}).splitlines()[1:] == ["A=1", "B='x y'"]


def test__render_casaos_uses_its_own_folder_under_another_name():
    text = CASAOS.replace(
        "/DATA/AppData/$AppID/config", "/DATA/AppData/jellyfin/config"
    )
    text = text.replace(
        "      - type: bind\n        source: /DATA/Media",
        "      - /DATA/AppData/jellyfin2/x:/x\n      - type: bind\n        source: /DATA/Media",
    )
    app = parse_casaos_compose(text, "repo")

    def sources(**kwargs):
        compose, _ = render_app(app, "films", "/d/films", "/d", {}, {}, **kwargs)
        volumes = yaml.safe_load(compose)["services"]["jellyfin"]["volumes"]
        return [
            v["source"] if isinstance(v, dict) else v.split(":")[0] for v in volumes
        ]

    # the folder the app names is its own; another app's folder stays that app's
    assert sources() == ["/d/films/config", "/d/jellyfin2/x", "/d/Media"]
    # an app installed before keeps its data where it is
    assert sources(own_data_folder=False) == [
        "/d/jellyfin/config",
        "/d/jellyfin2/x",
        "/d/Media",
    ]


def test__render_casaos_moves_the_web_port():
    app = parse_casaos_compose(CASAOS, "repo")
    compose, _ = render_app(app, "jellyfin", "/d/j", "/d", {"APP_PORT": "18090"}, {})
    assert published_ports(compose) == {18090}


def test__casaos_without_version_uses_the_image_tag():
    text = CASAOS.replace('  version: "12.2.0"\n', "").replace(
        "linuxserver/jellyfin:12.2ubu2604-ls53",
        "linuxserver/jellyfin:12.2ubu2604-ls53@sha256:abc",
    )
    app = parse_casaos_compose(text, "repo")
    assert app.version == "12.2ubu2604-ls53"
    assert app.package_version.startswith(
        "sha256:"
    )  # hash still detects package changes


VSCODE = """
services:
  app:
    image: linuxserver/vscode:1.142.0
    ports:
      - target: 3000
        published: 3000
      - target: 3001
        published: 3001
x-casaos:
  main: app
  port_map: "3000"
  title:
    en_us: Vscode
"""


def test__desktop_images_use_https():
    app = parse_casaos_compose(VSCODE, "bb")
    assert (app.web_port, app.web_target, app.web_scheme) == (3001, 3001, "https")
    compose, _ = render_app(app, "vscode", "/data/vscode", "/data", {}, {})
    ports = yaml.safe_load(compose)["services"]["app"]["ports"]
    assert [p["target"] for p in ports] == [3001]  # the HTTP port isn't published


def test__store_scheme_is_used():
    text = CASAOS.replace("\nx-casaos:\n", "\nx-casaos:\n  scheme: https\n", 1)
    app = parse_casaos_compose(text, "repo")
    assert app.web_scheme == "https"
    assert parse_casaos_compose(CASAOS, "repo").web_scheme == "http"


def test__env_values_with_quotes_survive_a_round_trip():
    from custom_components.docker_apps._compose import parse_env_file

    values = {
        "A": "it's",
        "B": 'say "hi"',
        "C": "both ' and \"",
        "D": "a b",
        "E": "plain",
    }
    assert parse_env_file(format_env(values)) == values


@pytest.mark.parametrize(
    ("limit", "value", "error"),
    [
        ("MAX_FILES", 3, "more than 3 files"),
        ("MAX_TEXT", 100, "MB of files"),
        ("MAX_UNPACKED", 2000, "GB unpacked"),
    ],
)
def test__a_repository_beyond_the_limits_is_refused(monkeypatch, limit, value, error):
    monkeypatch.setattr(store_module, limit, value)
    tipi = _tar(
        {f"appstore-master/apps/app{i}/docker-compose.yml": "x" * 60 for i in range(5)}
        | {"appstore-master/filler.bin": b"\0" * 3000}
    )
    with pytest.raises(ArchiveTooBig, match=error):
        parse_archive(tipi, KIND_RUNTIPI, "r")


def test__yaml_aliases_that_stand_for_billions_of_values_are_refused():
    bomb = 'a: &a ["x","x","x","x","x","x","x","x","x","x"]\n'
    for level in [chr(c) for c in range(ord("b"), ord("j"))]:
        prev = chr(ord(level) - 1)
        bomb += f"{level}: &{level} [{','.join([f'*{prev}'] * 10)}]\n"

    with pytest.raises(YamlTooBig, match="too many values"):
        safe_load(bomb)

    with pytest.raises(YamlTooBig):
        load_yaml(bomb)  # compose files too

    with pytest.raises(YamlTooBig, match="refers to itself"):
        safe_load("a: &a [*a]\n")


def test__compose_anchors_still_work():
    data = safe_load(
        "x-common: &common\n  restart: always\nservices:\n"
        "  a:\n    <<: *common\n    image: a\n  b:\n    <<: *common\n    image: b\n"
    )
    assert data["services"]["b"] == {"restart": "always", "image": "b"}


def test__one_broken_app_leaves_the_rest_of_the_store():
    casaos = _tar(
        {
            "store-main/Apps/Jellyfin/docker-compose.yml": CASAOS,
            "store-main/Apps/Broken/docker-compose.yml": "x-casaos: text\nservices: {}\n",
            "store-main/Apps/List/docker-compose.yml": "- a\n- b\n",
            "store-main/Apps/Odd/docker-compose.yml": (
                "services:\n  a: [1]\nx-casaos: {title: 5, category: [x]}\n"
            ),
        }
    )
    assert "Jellyfin" in [a.name for a in parse_archive(casaos, KIND_CASAOS, "r")]
    tipi = _tar(
        {
            "appstore-master/apps/good/config.json": TIPI_CONFIG,
            "appstore-master/apps/good/docker-compose.yml": TIPI_COMPOSE,
            "appstore-master/apps/bad/config.json": "[1, 2]",
            "appstore-master/apps/bad/docker-compose.yml": TIPI_COMPOSE,
            "appstore-master/apps/worse/config.json": '{"id": "worse", "form_fields": 5}',
            "appstore-master/apps/worse/docker-compose.yml": "[1]",
        }
    )
    assert [a.app_id for a in parse_archive(tipi, KIND_RUNTIPI, "r")] == ["immich"]


def test__store_links_and_web_path_stay_on_the_web():
    compose = yaml.safe_load(CASAOS)
    compose["x-casaos"] |= {
        "website": "javascript:alert(document.cookie)",
        "repo": " JAVASCRIPT:alert(1)",
        "icon": "data:image/svg+xml,<svg onload=alert(1)>",
        "index": "@evil.example/",
    }
    app = parse_casaos_compose(yaml.safe_dump(compose), "r")
    assert (app.website, app.source, app.icon) == (None, None, None)
    assert app.web_path == "/"
    compose["x-casaos"] |= {
        "website": "https://jellyfin.org",
        "index": "//evil.example",
    }
    app = parse_casaos_compose(yaml.safe_dump(compose), "r")
    assert app.website == "https://jellyfin.org"
    assert app.web_path == "/"


def test__store_fields_are_cleaned_to_their_type():
    config = json.loads(TIPI_CONFIG) | {
        "name": 123,
        "categories": "media",
        "port": "abc",
        "website": ["https://x"],
        "form_fields": [
            {"env_variable": "GOOD", "type": "evil", "min": "x", "label": ["l"]},
            {"env_variable": "A\nB=injected", "type": "text"},
            {"env_variable": 5},
            "not a field",
        ],
    }
    app = parse_runtipi(json.dumps(config), TIPI_COMPOSE, None, "tipi")
    assert app.name == "123"
    assert app.categories == ["media"]
    assert app.web_port is None and app.website is None
    assert [(v.key, v.type, v.min, v.label) for v in app.variables] == [
        ("GOOD", "text", None, "GOOD")
    ]


def test__env_values_round_trip_through_the_env_file():
    from custom_components.docker_apps._compose import parse_env_file

    env = {
        "A": "with space",
        "B": "has # hash",
        "C": "quote \" and ' both",
        "D": "dollar $HOME",
        "E": "back\\slash'",
        "F": "",
        "G": "\ttab at both ends\t",
        "H": "tab\t#not a comment",
        "I": r"password\t_more",
        "J": r"quote' and \ and $HOME",
    }
    assert parse_env_file(format_env(env)) == env


def test__parse_archive_reads_a_bytearray_as_downloaded():
    tipi = bytearray(
        _tar(
            {
                "appstore-master/apps/immich/config.json": TIPI_CONFIG,
                "appstore-master/apps/immich/docker-compose.yml": TIPI_COMPOSE,
            }
        )
    )
    assert [a.app_id for a in parse_archive(tipi, KIND_RUNTIPI, "r")] == ["immich"]


def test__yaml_uses_the_fast_loader_with_the_same_guard():
    from custom_components.docker_apps._yaml import GuardedLoader

    if hasattr(yaml, "CSafeLoader"):
        assert issubclass(GuardedLoader, yaml.CSafeLoader)

    assert load_yaml("a: !override [1]\nb: !reset\n")["a"].value == [1]
    with pytest.raises(YamlTooBig):
        safe_load("a: &a [*a]\n")


# as in the CasaOS store (Apps/2FAuth): one text per language, any case
TRANSLATED_CASAOS = """
name: 2fauth
services:
  2fauth:
    image: 2fauth/2fauth:6.1.3
x-casaos:
  main: 2fauth
  title:
    en_US: 2FAuth
  tagline:
    en_US: A web app to manage your 2FA accounts
    zh_CN: 一个用于管理您的两步验证帐户的Web应用程序
    de_DE: Eine Web-App zum Verwalten Ihrer 2FA-Konten
    pt_BR: Um aplicativo da web para gerenciar suas contas 2FA
  description:
    en_us: 2FAuth is a web based OTP generator
    de_de: 2FAuth ist ein webbasierter OTP-Generator
  release_notes:
    en_US: Fixes
    en_GB: Fixes
"""


def test__casaos_texts_keep_their_other_languages():
    app = parse_casaos_compose(TRANSLATED_CASAOS, "r")
    assert (app.name, app.tagline) == (
        "2FAuth",
        "A web app to manage your 2FA accounts",
    )
    assert app.description == "2FAuth is a web based OTP generator"
    # a translation like the English text (en_GB) is not kept
    assert "release_notes" not in app.translations
    assert "name" not in app.translations
    assert app.text("tagline", "de") == "Eine Web-App zum Verwalten Ihrer 2FA-Konten"
    assert app.text("tagline", "pt-BR").startswith("Um aplicativo")
    assert app.text("tagline", "zh-Hans").startswith("一个")
    assert app.text("description", "de") == "2FAuth ist ein webbasierter OTP-Generator"
    # no translation: English
    assert app.text("tagline", "fr") == "A web app to manage your 2FA accounts"
    assert app.text("name", "de") == "2FAuth"
    assert app.localized(None)["description"] == app.description


def test__translations_survive_the_cache():
    app = parse_casaos_compose(TRANSLATED_CASAOS, "r")
    cached = StoreApp.from_dict(app.as_dict())
    assert (
        cached.text("tagline", "de-DE") == "Eine Web-App zum Verwalten Ihrer 2FA-Konten"
    )


def test__docker_apps_title_and_description_per_language():
    text = """
services:
  app:
    image: nginx:1.27
x-docker-apps:
  title:
    en: Wiki
    bg: Уики
  description:
    en: A wiki
    de: Ein Wiki
"""
    app = parse_docker_apps_compose(text, "r", "wiki")
    assert app.name == "Wiki"
    assert app.app_id == "wiki"
    assert app.text("name", "bg") == "Уики"
    assert app.text("description", "de-AT") == "Ein Wiki"


def test__docker_apps_web_port_is_the_default_of_app_port():
    text = """
services:
  wiki:
    image: requarks/wiki:2.5.300
    ports:
      - ${APP_PORT}:3000
x-docker-apps:
  title: Wiki.js
  main: wiki
  port: "3080"
"""
    app = parse_docker_apps_compose(text, "r", "wiki")
    assert (app.web_port, app.web_target) == (3080, 3000)


def test__docker_apps_linuxserver_desktop_uses_https():
    text = """
services:
  web:
    image: lscr.io/linuxserver/firefox:latest
    ports: ["${APP_PORT}:3000", "3001:3001"]
x-docker-apps: {title: Firefox, port: "3000"}
"""
    app = parse_docker_apps_compose(text, "r", "firefox")
    assert (app.web_port, app.web_target, app.web_scheme) == (3001, 3001, "https")


def test__docker_apps_main_that_is_no_text_keeps_the_app():
    text = "x-docker-apps: {title: T, main: [web]}\nservices: {web: {image: x}}\n"
    app = parse_docker_apps_compose(text, "r")
    assert app is not None and app.main_service is None


def test__service_notes_are_in_the_language_asked():
    text = """
services:
  db:
    image: postgres:16
    x-docker-apps: {description: {de: Hallo, en: Hello}}
"""
    assert service_notes(text, "de")[0]["description"] == "Hallo"
    assert service_notes(text, "en")[0]["description"] == "Hello"
    assert service_notes(text)[0]["description"] == "Hello"


def test__english_is_the_default_text_unless_its_country_is_given():
    texts = {"en-gb": "Colour", "de": "Farbe"}
    # the English text is the default: en is not one of the other languages
    assert pick_translation(texts, "en") is None
    assert pick_translation(texts, "en-GB") == "Colour"
    assert pick_translation(texts, "de-AT") == "Farbe"


def test__archive_keeps_the_changelog_of_each_app():
    raw = _tar(
        {
            "store-main/Apps/one/compose.yaml": DOCKER_APPS_MIN.format(id="one"),
            "store-main/Apps/one/CHANGELOG.md": "## 1.0.0\n- First",
            "store-main/Apps/two/compose.yaml": DOCKER_APPS_MIN.format(id="two"),
            "store-main/CHANGELOG.md": "the store's own",
        }
    )
    apps = {a.app_id: a for a in parse_archive(raw, KIND_DOCKER_APPS, "r")}
    assert apps["one"].changelog == "## 1.0.0\n- First"
    assert apps["two"].changelog is None
    # kept in the catalog, but not sent with the app list
    assert "changelog" not in apps["one"].as_dict(with_compose=False)
    assert StoreApp.from_dict(apps["one"].as_dict()).changelog == "## 1.0.0\n- First"


DOCKER_APPS_MIN = """services:
  web:
    image: nginx:1.27.0
x-docker-apps:
  id: {id}
  title: App {id}
  version: "1.0.0"
"""


def test__release_url_is_only_a_web_link():
    text = DOCKER_APPS_MIN.format(id="one") + "  release_url: {url}\n"
    app = parse_docker_apps_compose(
        text.format(url="https://example.com/r"), "r", "one"
    )
    assert app.release_url == "https://example.com/r"
    app = parse_docker_apps_compose(text.format(url="javascript:alert(1)"), "r", "one")
    assert app.release_url is None
