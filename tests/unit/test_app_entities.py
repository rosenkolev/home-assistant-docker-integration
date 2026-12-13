"""The ports an app's entities may call."""

from types import SimpleNamespace

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, Unauthorized

from custom_components.docker_apps import app_entities
from custom_components.docker_apps._access import PORT_ACCESS
from custom_components.docker_apps._definition import (
    Command,
    EntityDefinition,
    parse_definition,
)
from custom_components.docker_apps.app_entities import (
    AppEntities,
    AppHttp,
    DeclaredButton,
    DeclaredSensor,
    is_on,
)
from custom_components.docker_apps.entity import app_web


def app_http(store: dict | None, ports: list[str]) -> AppHttp:
    container = SimpleNamespace(ports=ports, running=True)
    runtime = SimpleNamespace(
        manager=SimpleNamespace(
            get=lambda key: SimpleNamespace(store=store),
            self_inspect={"HostConfig": {"NetworkMode": "host"}},
        ),
        docker=SimpleNamespace(
            data=SimpleNamespace(apps={}, app_containers=lambda key: [container])
        ),
        client=SimpleNamespace(url="unix:///var/run/docker.sock"),
    )
    return AppHttp(None, SimpleNamespace(runtime_data=runtime), "speaker")


def test__a_store_app_calls_its_own_and_allowed_ports_only():
    http = app_http(
        {"access": [PORT_ACCESS.format(port=8780)]}, ["8081:80/tcp", "5353:5353/udp"]
    )
    assert http.url(Command(path="/x", port=8081)) == "http://127.0.0.1:8081/x"
    assert http.url(Command(path="/x", port=8780)) == "http://127.0.0.1:8780/x"
    with pytest.raises(HomeAssistantError, match="may not call port 2375"):
        http.url(Command(path="/x", port=2375))

    # the calls are HTTP over TCP: a UDP port of the app is not its own TCP port
    with pytest.raises(HomeAssistantError, match="may not call port 5353"):
        http.url(Command(path="/x", port=5353))


def test__an_app_the_user_wrote_calls_any_port():
    http = app_http(None, [])
    assert http.url(Command(path="/x", port=2375)) == "http://127.0.0.1:2375/x"


@pytest.mark.parametrize(
    ("admin", "user", "allowed"),
    [
        (False, "guest", True),
        (True, "guest", False),
        (True, "owner", True),
        (True, None, True),  # an automation or script
    ],
)
async def test__an_admin_entity_is_for_administrators(admin, user, allowed):
    entity_def = EntityDefinition(
        key="reset", platform="button", press=Command(path="/reset"), admin=admin
    )
    sent = []

    async def command(cmd, value=None):
        sent.append(cmd.path)

    http = SimpleNamespace(async_command=command)
    button = DeclaredButton.__new__(DeclaredButton)
    button.http, button.entity_def = http, entity_def
    users = {
        "guest": SimpleNamespace(is_admin=False),
        "owner": SimpleNamespace(is_admin=True),
    }

    async def get_user(user_id):
        return users.get(user_id)

    button.hass = SimpleNamespace(auth=SimpleNamespace(async_get_user=get_user))
    button._context = Context(user_id=user)
    if allowed:
        await button.async_press()
        assert sent == ["/reset"]
    else:
        with pytest.raises(Unauthorized):
            await button.async_press()

        assert sent == []


def test__admin_is_read_for_controls_only():
    data = {
        "x-docker-apps": {
            "entities": {
                "reset": {"platform": "button", "admin": True, "press": {"path": "/r"}},
                "level": {"platform": "sensor", "value": "x", "admin": True},
            }
        }
    }
    definition = parse_definition(data)
    assert definition.entities["reset"].admin
    # a sensor only shows a value: the key is refused there
    assert "level" not in definition.entities


def test__is_on():
    assert is_on("on") and is_on(1) and is_on([1])
    assert not is_on("off") and not is_on("0") and not is_on(0) and not is_on([])
    assert is_on(None) is None


def test__an_app_that_starts_is_polled_at_once():
    http = app_http({}, [])
    (container,) = http.runtime.docker.data.app_containers("speaker")
    http.coordinator = SimpleNamespace()
    polls = []

    def task(hass, job, name):
        job.close()  # the poll itself is tested below
        polls.append(name)

    entities = AppEntities(None, SimpleNamespace(async_create_background_task=task))
    entities.apps["speaker"] = http
    container.running = False
    entities.async_poll_started()
    assert polls == []
    container.running = True
    entities.async_poll_started()
    entities.async_poll_started()  # another Docker event: still running
    assert len(polls) == 1
    container.running = False
    entities.async_poll_started()
    container.running = True
    entities.async_poll_started()
    assert len(polls) == 2


async def test__a_started_app_is_polled_until_it_answers(monkeypatch):
    # right after a start the app may not listen yet
    monkeypatch.setattr(app_entities, "START_POLLS", (0, 0, 0, 0))
    http = app_http({}, [])
    answers = iter([False, False, True])
    polls = []

    async def refresh():
        polls.append(1)
        http.coordinator.last_update_success = next(answers)

    http.coordinator = SimpleNamespace(async_refresh=refresh, last_update_success=False)
    await http.async_poll_after_start()
    assert len(polls) == 3  # no more after it answered


def sensor(value, **definition) -> DeclaredSensor:
    entity = DeclaredSensor.__new__(DeclaredSensor)
    entity.http = SimpleNamespace(coordinator=SimpleNamespace(data={"v": value}))
    entity.apply(EntityDefinition(key="v", platform="sensor", value="v", **definition))
    return entity


def test__a_numeric_sensor_shows_no_text():
    # Home Assistant refuses a text for a numeric device class on every update
    assert sensor("good", device_class="aqi").native_value is None
    assert sensor("42", device_class="aqi").native_value == 42.0
    assert sensor("good", device_class="enum").native_value == "good"
    assert sensor("good").native_value == "good"


async def test__an_entity_dropped_before_it_was_added_removes_itself():
    tasks = []
    button = DeclaredButton.__new__(DeclaredButton)
    button.http = SimpleNamespace()  # no runtime: nothing more is set up
    button.hass = SimpleNamespace(async_create_task=tasks.append)
    button.async_remove = lambda: "remove"
    button.dropped = True
    await button.async_added_to_hass()
    assert tasks == ["remove"]


def test__a_store_app_without_a_web_port_has_no_web_ui():
    def web(store):
        runtime = app_http(store, ["1883:1883/tcp"]).runtime
        runtime.manager.get = lambda key: SimpleNamespace(
            store=store, store_app_id=None
        )
        return app_web(runtime, SimpleNamespace(key="speaker"))

    # a broker: its port is no web page
    assert web({"web_port": None, "web_target": None}) is None
    assert web({"web_port": 8080, "web_target": None}) == ("8080", "/", "http")
    # an app of the user's own: its first port
    assert web(None) == ("1883", "/", "http")
