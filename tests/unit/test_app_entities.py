"""The ports an app's entities may call."""

from types import SimpleNamespace

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.docker_apps._access import PORT_ACCESS
from custom_components.docker_apps._definition import Command
from custom_components.docker_apps.app_entities import AppHttp, is_on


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
    http = app_http({"access": [PORT_ACCESS.format(port=8780)]}, ["8081:80/tcp"])
    assert http.url(Command(path="/x", port=8081)) == "http://127.0.0.1:8081/x"
    assert http.url(Command(path="/x", port=8780)) == "http://127.0.0.1:8780/x"
    with pytest.raises(HomeAssistantError, match="may not call port 2375"):
        http.url(Command(path="/x", port=2375))


def test__an_app_the_user_wrote_calls_any_port():
    http = app_http(None, [])
    assert http.url(Command(path="/x", port=2375)) == "http://127.0.0.1:2375/x"


def test__is_on():
    assert is_on("on") and is_on(1) and is_on([1])
    assert not is_on("off") and not is_on("0") and not is_on(0) and not is_on([])
    assert is_on(None) is None
