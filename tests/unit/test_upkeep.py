"""Dependency upkeep: devices, restarts after a reboot, updates of required apps,
requirements missing on install, and MQTT broker changes."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.docker_apps import apps as apps_module
from custom_components.docker_apps._definition import parse_definition
from custom_components.docker_apps._models import ContainerInfo
from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps.apps import (
    AppError,
    local_probe,
    set_env_values,
    started_early,
)
from tests.unit.test_dependencies import DB, WEB, install
from tests.unit.test_mqtt_connect import SPEAKER, with_broker
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

T0 = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)


def test__a_device_requirement():
    definition = parse_definition(
        {"x-docker-apps": {"requires": [{"device": "/dev/cec1", "timeout": "2m"}]}}
    )
    assert definition.requires[0].device == "/dev/cec1"
    assert definition.requires[0].timeout == 120
    for wrong in ("/mnt/media", "/dev/../etc", "/dev/"):
        bad = parse_definition({"x-docker-apps": {"requires": [{"device": wrong}]}})
        assert not bad.requires and "device path" in bad.problems[0]


NEEDY = WEB.replace(
    "timeout: 5s", "timeout: 5s\n    - device: /dev/cec1\n      timeout: 1"
)


@pytest.fixture(autouse=True)
def no_devices(manager):  # noqa: F811
    """The host has no device, unless a test says so."""

    async def probe(device=None):
        return ""

    manager.async_probe = probe


async def test__an_app_waits_for_its_device(manager, monkeypatch):  # noqa: F811
    monkeypatch.setattr(apps_module.asyncio, "sleep", _no_wait)
    # there at the install, and late at the start
    answers = iter(["device=yes", "", "", "device=yes"])
    asked = []

    async def probe(device=None):
        asked.append(device)
        return next(answers)

    manager.async_probe = probe
    text = SPEAKER.replace("mqtt: true", "requires: [{device: /dev/cec1}]")
    await install(manager, text)
    assert asked == ["/dev/cec1"] * 4


async def test__a_missing_device_stops_the_start(manager):  # noqa: F811
    answers = iter(["device=yes"])  # gone after the install began

    async def probe(device=None):
        return next(answers, "")

    manager.async_probe = probe
    text = SPEAKER.replace("mqtt: true", "requires: [{device: /dev/cec1, timeout: 1}]")
    with pytest.raises(AppError, match="/dev/cec1, required by speaker, is not there"):
        await install(manager, text)


def test__local_probe(tmp_path):
    (tmp_path / "proc" / "device-tree").mkdir(parents=True)
    (tmp_path / "proc" / "device-tree" / "compatible").write_bytes(b"rockchip,rk3588\0")
    (tmp_path / "sys" / "class" / "drm" / "card0" / "device").mkdir(parents=True)
    (tmp_path / "sys" / "class" / "drm" / "card0" / "device" / "vendor").write_text(
        "0x10de\n"
    )
    (tmp_path / "dev" / "dri").mkdir(parents=True)
    (tmp_path / "dev" / "cec1").write_text("")
    probe = local_probe("/dev/cec1", str(tmp_path))
    lines = probe.splitlines()
    assert "compatible=rockchip,rk3588" in lines
    assert "vendor=0x10de" in lines
    assert "dev=cec1" in lines and "device=yes" in lines
    assert "device=yes" not in local_probe("/dev/cec2", str(tmp_path))


def running(service, started, health=None):
    return ContainerInfo(
        key=service,
        id=service,
        name=service,
        app_key=service,
        project=service,
        service=service,
        image="x",
        image_id="x",
        state="running",
        health=health,
        started_at=started,
    )


def test__started_early():
    web = [running("web", T0)]
    db = [running("db", T0 + timedelta(seconds=20))]
    assert started_early(web, db, healthy=False) == T0 + timedelta(seconds=20)
    # after what it requires: fine
    assert started_early([running("web", T0 + timedelta(minutes=1))], db, False) is None
    # what it requires was restarted much later: it ran fine without that
    late = [running("db", T0 + timedelta(hours=3))]
    assert started_early(web, late, False) is None
    # not healthy yet: checked again later
    starting = [running("db", T0 + timedelta(seconds=20), "starting")]
    assert started_early(web, starting, healthy=True) is None


async def test__an_app_that_started_too_early_is_restarted_once(manager):  # noqa: F811
    await install(manager, DB)
    await install(manager, WEB)
    data = await manager.client.async_fetch()
    await manager.async_refresh_definitions(data)
    for container in data.containers.values():
        early = container.app_key == "web"
        container.started_at = T0 if early else T0 + timedelta(seconds=30)

    manager.client.calls.clear()
    assert await manager.async_restart_early_starters(data) == ["web"]
    assert ("restart", "web-web-1") in manager.client.calls
    # the same boot: not again
    assert await manager.async_restart_early_starters(data) == []


async def test__an_update_stops_the_apps_that_require_it(manager):  # noqa: F811
    await install(manager, DB)
    await install(manager, WEB)
    data = await manager.client.async_fetch()
    await manager.async_refresh_definitions(data)
    assert manager.dependents("db", data) == ["web"]
    manager.client.calls.clear()
    newer = parse_docker_apps_compose(
        DB.replace("postgres:16", "postgres:16.1"), "repo"
    )
    update = SimpleNamespace(store_app=newer)
    await manager.async_update(data.apps["db"], update, data)
    calls = manager.client.calls
    stop = calls.index(("stop", "web-web-1"))
    pull = calls.index(("pull", "postgres:16.1"))
    start = max(i for i, c in enumerate(calls) if c == ("start", "web-web-1"))
    assert stop < pull < start


async def test__missing_requirements_refuse_the_install(manager):  # noqa: F811
    manager.client.calls.clear()
    with pytest.raises(AppError, match="db, which is not installed; /dev/cec1, which"):
        await install(manager, NEEDY)

    # refused before anything is pulled
    assert not [c for c in manager.client.calls if c[0] == "pull"]


async def test__an_install_anyway_starts_without_them(manager):  # noqa: F811
    data = await manager.client.async_fetch()
    key = await manager.async_install_store_app(
        parse_docker_apps_compose(NEEDY, "repo"), data=data, ignore_requirements=True
    )
    assert manager.get(key).ignored_requirements == ["app:db", "device:/dev/cec1"]
    # also on each later start
    await manager.async_app_action(key, await manager.client.async_fetch(), "restart")

    # the ignored app is used once it is there
    await install(manager, DB)
    data = await manager.client.async_fetch()
    await manager.async_app_action("db", data, "stop")
    manager.client.calls.clear()
    await manager.async_app_action(key, await manager.client.async_fetch(), "restart")
    assert ("start", "db-db-1") in manager.client.calls


async def test__requirement_states(manager):  # noqa: F811
    async def answers(address):
        return False

    manager._async_port_answers = answers
    await install(manager, DB)
    definition = parse_definition(
        {
            "x-docker-apps": {
                "requires": [
                    {"app": "db"},
                    {"app": "mqtt", "required": False},
                    {"port": "nas:5432"},
                ]
            }
        }
    )

    async def met():
        states = await manager.async_requirement_states(
            definition, await manager.client.async_fetch()
        )
        return [s["met"] for s in states]

    assert await met() == [True, False, False]
    # the port can be the one of the stopped app, which is started first
    await manager.async_app_action("db", await manager.client.async_fetch(), "stop")
    assert await met() == [True, False, None]


async def test__an_ignored_port_is_waited_for_once_its_app_is_there(
    manager,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(apps_module.asyncio, "sleep", _no_wait)
    text = WEB.replace("timeout: 5s", "timeout: 5s\n    - port: nas:5432")
    asked = []
    answers = iter([False] * 2)  # the install, and the first try after it

    async def port_answers(address):
        asked.append(address)
        return next(answers, True)

    manager._async_port_answers = port_answers
    key = await manager.async_install_store_app(
        parse_docker_apps_compose(text, "repo"),
        data=await manager.client.async_fetch(),
        ignore_requirements=True,
    )
    assert manager.get(key).ignored_requirements == ["app:db", "port:nas:5432"]
    await install(manager, DB)
    await manager.async_app_action("db", await manager.client.async_fetch(), "stop")
    asked.clear()
    # its app is started first: the port is the one of that app, so it is waited for
    await manager.async_app_action(key, await manager.client.async_fetch(), "restart")
    assert len(asked) == 2


NOT_STARTED = WEB.replace("timeout: 5s", "timeout: 5s\n      start: false")


async def test__a_stopped_app_that_is_not_started_refuses_the_install(
    manager,  # noqa: F811
):
    await install(manager, DB)
    await manager.async_app_action("db", await manager.client.async_fetch(), "stop")
    manager.client.calls.clear()
    with pytest.raises(AppError, match="requires db, which is stopped"):
        await install(manager, NOT_STARTED)

    assert not [c for c in manager.client.calls if c[0] == "pull"]
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(NOT_STARTED, "repo"),
        data=data,
        ignore_requirements=True,
    )
    assert ("start", "db-db-1") not in manager.client.calls


async def test__a_reinstall_requires_what_the_override_says(manager, tmp_path):  # noqa: F811
    await install(manager, DB)
    key = await install(manager, WEB)
    override = tmp_path / "apps" / key / "compose.override.yaml"
    override.write_text(
        "services: {}\nx-docker-apps:\n  requires: !override []\n", "utf-8"
    )
    data = await manager.client.async_fetch()
    await manager.async_uninstall(data.apps[key], data)
    data = await manager.client.async_fetch()
    await manager.async_uninstall(data.apps["db"], data)
    assert await install(manager, WEB) == key


async def test__a_variable_removed_and_added_again_has_the_new_value(
    manager,  # noqa: F811
    tmp_path,
):
    await install(manager, DB)
    app = (await manager.client.async_fetch()).apps["db"]

    async def change(values, remove=None):
        data = await manager.client.async_fetch()
        await manager.async_set_environment(app, "db", values, data, remove)

    await change({"MINE": "1"})
    await change({"MINE": "2"}, remove=["MINE"])
    environment = await manager.async_environment(app)
    assert environment["services"]["db"]["MINE"] == "2"


def test__set_env_values():
    text = "# mine\nMQTT_HOST=old\nOTHER=1\n"
    assert set_env_values(text, {"MQTT_HOST": "new", "MQTT_PASSWORD": "a b"}) == (
        "# mine\nMQTT_HOST=new\nOTHER=1\nMQTT_PASSWORD='a b'\n"
    )


async def test__a_new_broker_reaches_the_apps(manager, tmp_path):  # noqa: F811
    with_broker(manager.hass, {"broker": "192.168.0.5", "password": "old"})
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(SPEAKER, "repo"), data=data, allow_host_access=True
    )
    data = await manager.client.async_fetch()
    await manager.async_refresh_definitions(data)
    assert await manager.async_sync_mqtt(data) == []  # nothing changed

    with_broker(manager.hass, {"broker": "192.168.0.5", "password": "new"})
    assert await manager.async_sync_mqtt(data) == ["speaker"]
    env = (tmp_path / "apps" / "speaker" / ".env").read_text("utf-8")
    assert "MQTT_PASSWORD=new" in env
    assert manager.get("speaker").store["values"]["MQTT_PASSWORD"] == "new"
    container = next(iter(manager.client.containers.values()))
    assert "MQTT_PASSWORD=new" in container["Config"]["Env"]


async def _no_wait(_seconds):
    return None
