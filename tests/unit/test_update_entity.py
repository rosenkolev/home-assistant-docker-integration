"""The release notes Home Assistant's update dialog shows for a store app."""

from types import SimpleNamespace

from custom_components.docker_apps._store import KIND_DOCKER_APPS, StoreApp
from custom_components.docker_apps.apps import AppUpdate
from custom_components.docker_apps.update import AppUpdateEntity


class Entity(AppUpdateEntity):
    _update = None  # the app's update check, set by the test


async def notes(update: AppUpdate) -> str:
    entity = Entity.__new__(Entity)
    entity._update = update
    entity.app_key = "a"
    # no rollback history
    entity.runtime = SimpleNamespace(
        manager=SimpleNamespace(history_versions=lambda key: [])
    )
    return await entity.async_release_notes()


def update(**app) -> AppUpdate:
    store_app = StoreApp("r.a", "r", "a", KIND_DOCKER_APPS, "Wiki", "2.0", "1", **app)
    return AppUpdate("a", "1.0", "2.0", store_app=store_app)


async def test__release_notes():
    found = update()
    found.release_notes = "- Faster"
    text = await notes(found)
    assert "- Faster" in text
    assert "No release notes" not in text


async def test__without_notes_a_message_and_the_app_page():
    text = await notes(update(website="https://wiki.example"))
    assert (
        "No release notes for this update. "
        "[Open the app's web page](https://wiki.example)" in text
    )

    text = await notes(update())
    assert "No release notes for this update." in text
    assert "web page" not in text
