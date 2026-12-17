"""Variables of optional services: asked only when the service is on."""

import pytest

from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps.apps import AppError
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

PHOTOS = """
x-docker-apps:
  title: Photos
  variables:
    - key: ADMIN
      label: Admin
      required: true
    - key: ML_KEY
      label: Machine learning key
      required: true
      service: ml
    - key: ML_MODEL
      label: Model
      default: small
      service: [ml]
services:
  app:
    image: photos:1
  ml:
    image: photos-ml:1
    x-docker-apps:
      optional: true
      enabled: false
"""


def test__a_variable_names_its_services():
    app = parse_docker_apps_compose(PHOTOS, "repo")
    by_key = {v.key: v for v in app.variables}
    assert by_key["ADMIN"].services is None
    assert by_key["ML_KEY"].services == ["ml"]
    assert by_key["ML_KEY"].asked({"app", "ml"})
    assert not by_key["ML_KEY"].asked({"app"})
    assert by_key["ADMIN"].asked(set())


async def test__a_variable_of_a_service_that_is_off_is_not_asked(manager, tmp_path):  # noqa: F811
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(PHOTOS, "repo"), data=data, values={"ADMIN": "me"}
    )
    env = (tmp_path / "apps" / "photos" / ".env").read_text("utf-8")
    # the default still goes to .env, for when the service is turned on
    assert "ML_MODEL=small" in env


async def test__a_variable_of_a_service_turned_on_is_asked(manager):  # noqa: F811
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match="needs a value for: Machine learning key"):
        await manager.async_install_store_app(
            parse_docker_apps_compose(PHOTOS, "repo"),
            data=data,
            values={"ADMIN": "me"},
            services={"ml": True},
        )


async def test__turning_a_service_on_takes_its_variables(manager, tmp_path):  # noqa: F811
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(PHOTOS, "repo"), data=data, values={"ADMIN": "me"}
    )
    data = await manager.client.async_fetch()
    app = data.apps["photos"]
    asked = await manager.async_service_variables(app)
    assert [(v["key"], v["value"]) for v in asked] == [
        ("ML_KEY", ""),
        ("ML_MODEL", "small"),
    ]
    with pytest.raises(AppError, match="needs a value for: Machine learning key"):
        await manager.async_set_services(app, {"ml": True}, data)

    await manager.async_set_services(app, {"ml": True}, data, {"ML_KEY": "k1"})
    env = (tmp_path / "apps" / "photos" / ".env").read_text("utf-8")
    assert "ML_KEY=k1" in env
    assert manager.get("photos").store["values"]["ML_KEY"] == "k1"
    images = sorted(c["Image"] for c in manager.client.containers.values())
    assert images == ["photos-ml:1", "photos:1"]
