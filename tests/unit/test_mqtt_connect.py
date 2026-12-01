"""MQTT connect: an app that wants MQTT gets the broker of the MQTT integration."""

from types import SimpleNamespace

from custom_components.docker_apps._compose import load_yaml
from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps.apps import mqtt_values
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

SPEAKER = """
x-docker-apps:
  title: Speaker
  mqtt: true
services:
  speaker:
    image: speaker:1
    environment:
      MQTT_HOST: ""
"""


def with_broker(hass, broker: dict | None):
    entries = [SimpleNamespace(data=broker)] if broker else []
    hass.config_entries = SimpleNamespace(async_entries=lambda domain: entries)


def test__mqtt_values():
    hass = SimpleNamespace()
    names = {
        "host": "H",
        "port": "P",
        "username": "U",
        "password": "W",
    }
    with_broker(hass, None)
    assert mqtt_values(hass, names) == {}
    with_broker(hass, {"broker": "127.0.0.1", "username": "speaker", "password": "x"})
    assert mqtt_values(hass, names) == {
        "H": "host.docker.internal",
        "P": "1883",
        "U": "speaker",
        "W": "x",
    }
    assert mqtt_values(hass, None) == {}


async def test__install_connects_the_app_to_the_broker(manager, tmp_path):  # noqa: F811
    with_broker(
        manager.hass,
        {"broker": "192.168.0.5", "port": 1883, "username": "u", "password": "p"},
    )
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(SPEAKER, "repo"), data=data
    )
    folder = tmp_path / "apps" / "speaker"
    env = (folder / ".env").read_text("utf-8")
    assert "MQTT_HOST=192.168.0.5" in env and "MQTT_PASSWORD=p" in env
    override = load_yaml((folder / "compose.override.yaml").read_text("utf-8"))
    environment = override["services"]["speaker"]["environment"]
    # the app's empty value is replaced by the broker from .env
    assert environment["MQTT_HOST"] == "${MQTT_HOST}"
    container = next(iter(manager.client.containers.values()))
    assert "MQTT_HOST=192.168.0.5" in container["Config"]["Env"]


async def test__the_users_broker_wins(manager, tmp_path):  # noqa: F811
    with_broker(manager.hass, {"broker": "192.168.0.5", "password": "ha"})
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(SPEAKER, "repo"),
        data=data,
        values={"MQTT_HOST": "10.0.0.9"},
    )
    env = (tmp_path / "apps" / "speaker" / ".env").read_text("utf-8")
    assert "MQTT_HOST=10.0.0.9" in env


async def test__a_wrong_mqtt_service_is_left_out(manager, tmp_path):  # noqa: F811
    with_broker(manager.hass, {"broker": "192.168.0.5"})
    text = SPEAKER.replace("mqtt: true", "mqtt: {service: speaker-ui}")
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(text, "repo"), data=data
    )
    override = (tmp_path / "apps" / "speaker" / "compose.override.yaml").read_text(
        "utf-8"
    )
    assert "speaker-ui" not in override


async def test__without_mqtt_the_app_is_installed_as_it_is(manager, tmp_path):  # noqa: F811
    with_broker(manager.hass, None)
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(SPEAKER, "repo"), data=data
    )
    override = (tmp_path / "apps" / "speaker" / "compose.override.yaml").read_text(
        "utf-8"
    )
    assert "MQTT" not in override
