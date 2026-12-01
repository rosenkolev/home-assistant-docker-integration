"""Optional services: chosen on install, turned on and off later."""

import pytest

from custom_components.docker_apps._compose import load_yaml
from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps.apps import AppError
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

COMPOSE = """
x-docker-apps:
  title: Notes
services:
  web:
    image: notes:1
    depends_on: [db]
  db:
    image: postgres:16
    x-docker-apps:
      description: Own database
      optional: true
  office:
    image: office:1
    profiles: [office]
  preview:
    image: preview:1
    x-docker-apps:
      optional: true
      enabled: false
"""


def services_of(apps) -> set[str]:
    return {
        c["Labels"]["com.docker.compose.service"]
        for c in apps.client.containers.values()
    }


async def install(apps, **choices):
    data = await apps.client.async_fetch()
    app = parse_docker_apps_compose(COMPOSE, "repo")
    return await apps.async_install_store_app(app, data=data, services=choices)


async def test__install_starts_the_defaults_and_the_choices(manager, tmp_path):  # noqa: F811
    await install(manager, office=True, db=False)
    assert services_of(manager) == {"web", "office"}
    override = load_yaml(
        (tmp_path / "apps" / "notes" / "compose.override.yaml").read_text("utf-8")
    )
    assert override["services"]["db"]["profiles"] == ["off"]
    assert override["services"]["preview"]["profiles"] == ["off"]


async def test__an_update_keeps_a_service_the_user_turned_on(manager):  # noqa: F811
    await install(manager, preview=True)
    assert "preview" in services_of(manager)
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(COMPOSE, "repo"),
        app_key="notes",
        is_update=True,
        data=data,
    )
    assert "preview" in services_of(manager)


async def test__an_update_doesnt_turn_off_a_service_the_app_had(manager):  # noqa: F811
    # version 1: worker is required; version 2 makes it optional and off
    first = COMPOSE + "  worker:\n    image: worker:1\n"
    second = first.replace(
        "    image: worker:1\n",
        "    image: worker:1\n    x-docker-apps: {optional: true, enabled: false}\n",
    )
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(first, "repo"), data=data
    )
    await manager.async_install_store_app(
        parse_docker_apps_compose(second, "repo"),
        app_key="notes",
        is_update=True,
        data=await manager.client.async_fetch(),
    )
    assert "worker" in services_of(manager)


async def test__an_update_that_drops_a_service_drops_its_settings(manager, tmp_path):  # noqa: F811
    await install(manager, preview=True)
    override_file = tmp_path / "apps" / "notes" / "compose.override.yaml"
    # the user's own service, with an image, is not the package's to drop
    override_file.write_text(
        override_file.read_text("utf-8") + "  mine:\n    image: mine:1\n", "utf-8"
    )
    # the next package has no preview service
    without = COMPOSE.split("  preview:")[0]
    await manager.async_install_store_app(
        parse_docker_apps_compose(without, "repo"),
        app_key="notes",
        is_update=True,
        data=await manager.client.async_fetch(),
    )
    services = load_yaml(override_file.read_text("utf-8"))["services"]
    assert "preview" not in services
    assert services["mine"] == {"image": "mine:1"}


async def test__settings_leave_profile_services_started_by_hand(manager):  # noqa: F811
    await install(manager)
    data = await manager.client.async_fetch()
    app = data.apps["notes"]
    # as `docker compose --profile office up` would
    manager.client.add_container(
        "notes-office-1", "office:1", project="notes", service="office"
    )
    await manager.async_set_environment(app, "web", {"A": "1"}, data)
    assert "office" in services_of(manager)


async def test__required_services_cant_be_turned_off(manager):  # noqa: F811
    with pytest.raises(AppError, match="required"):
        await install(manager, web=False)
    assert not manager.client.containers


async def test__services_are_turned_on_and_off_later(manager):  # noqa: F811
    await install(manager)
    assert services_of(manager) == {"web", "db"}
    data = await manager.client.async_fetch()
    app = data.apps["notes"]
    listed = {s["name"]: s for s in await manager.async_services(app)}
    assert listed["db"]["optional"] and listed["db"]["on"]
    assert listed["db"]["needed_by"] == ["web"]
    assert listed["office"]["optional"] and not listed["office"]["on"]
    assert not listed["web"]["optional"]

    await manager.async_set_services(app, {"office": True, "db": False}, data)
    assert services_of(manager) == {"web", "office"}
    listed = {s["name"]: s for s in await manager.async_services(app)}
    # on by the user, it stays optional: it can be turned off again
    assert listed["office"]["optional"] and listed["office"]["on"]

    await manager.async_set_services(app, {"office": False, "db": True}, data)
    assert services_of(manager) == {"web", "db"}
    with pytest.raises(AppError, match="required"):
        await manager.async_set_services(app, {"web": False}, data)
