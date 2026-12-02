"""Apps that require other apps, and services started in dependency order."""

import pytest

from custom_components.docker_apps._definition import AppDefinition, Requirement
from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps.apps import AppError, requirement_met
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

DB = """
x-docker-apps:
  title: Db
services:
  db:
    image: postgres:16
"""
WEB = """
x-docker-apps:
  title: Web
  requires:
    - app: db
      timeout: 5s
services:
  web:
    image: web:1
    depends_on: [cache]
  cache:
    image: redis:7
"""


async def install(apps, text):
    data = await apps.client.async_fetch()
    return await apps.async_install_store_app(
        parse_docker_apps_compose(text, "repo"), data=data
    )


def started(apps) -> list[str]:
    return [name for action, name in apps.client.calls if action == "start"]


async def test__a_required_app_is_started_first(manager):  # noqa: F811
    await install(manager, DB)
    await install(manager, WEB)
    data = await manager.client.async_fetch()
    await manager.async_app_action("db", data, "stop")
    await manager.async_app_action("web", data, "stop")
    manager.client.calls.clear()

    await manager.async_app_action("web", await manager.client.async_fetch(), "start")
    # the required app, then the services in dependency order
    assert started(manager) == ["db-db-1", "web-cache-1", "web-web-1"]
    assert "web" not in manager.busy  # the waiting status is gone


async def test__a_dependency_without_a_container_is_left_out(manager):  # noqa: F811
    await install(manager, DB)
    await install(manager, WEB)
    data = await manager.client.async_fetch()
    cache = next(c for c in data.app_containers("web") if c.service == "cache")
    await manager.client.async_container_remove(cache.id)
    manager.client.calls.clear()
    await manager.async_app_action("web", await manager.client.async_fetch(), "restart")
    assert [n for a, n in manager.client.calls if a == "restart"] == ["web-web-1"]


async def test__a_missing_required_app_stops_the_install(manager):  # noqa: F811
    with pytest.raises(AppError, match="requires db, which is not installed"):
        await install(manager, WEB)


OPTIONAL_DB = WEB.replace("timeout: 5s", "timeout: 5s\n      required: false")


async def test__an_app_not_required_may_be_missing(manager):  # noqa: F811
    assert await install(manager, OPTIONAL_DB) == "web"


async def test__an_app_not_required_starts_first_when_installed(manager):  # noqa: F811
    await install(manager, DB)
    await install(manager, OPTIONAL_DB)
    await manager.async_app_action("db", await manager.client.async_fetch(), "stop")
    manager.client.calls.clear()
    await manager.async_app_action("web", await manager.client.async_fetch(), "start")
    assert started(manager)[0] == "db-db-1"


async def test__apps_that_require_each_other_are_refused(manager):  # noqa: F811
    await install(manager, DB)
    await install(manager, WEB)
    data = await manager.client.async_fetch()
    await manager.async_refresh_definitions(data)
    # db now requires web, which requires db
    db = AppDefinition(requires=[Requirement(app="web", timeout=5)])
    with pytest.raises(AppError, match="can't require each other"):
        await manager._async_requirements("db", db, data)


async def test__required_by_lists_the_apps_that_need_an_app(manager):  # noqa: F811
    await install(manager, DB)
    await install(manager, WEB)
    data = await manager.client.async_fetch()
    assert await manager.async_refresh_definitions(data)
    assert manager.required_by(data) == {"db": ["web"]}
    # nothing changed on disk: nothing read again
    assert not await manager.async_refresh_definitions(data)


def test__requirement_met():
    running = {"State": {"Running": True, "Status": "running"}}
    assert requirement_met(running, healthy=False)
    starting = {"State": {"Running": True, "Health": {"Status": "starting"}}}
    assert requirement_met(starting, healthy=False)
    assert not requirement_met(starting, healthy=True)
    stopped = {
        "State": {"Running": False, "Status": "exited", "ExitCode": 0},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
    }
    assert not requirement_met(stopped, healthy=False)
    one_off = {"State": {"Running": False, "Status": "exited", "ExitCode": 0}}
    assert requirement_met(one_off, healthy=False)
