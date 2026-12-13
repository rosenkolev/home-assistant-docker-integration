"""Release notes of store updates: the store's notes, else those read from its
release_url (a release of a git host's API, or a text file)."""

import json

import pytest

from custom_components.docker_apps import _release_notes
from custom_components.docker_apps._release_notes import release_notes
from custom_components.docker_apps._store import KIND_DOCKER_APPS, StoreApp
from tests.unit.test_apps import FakeHttp

API = "https://api.github.com/repos/o/r/releases/latest"


@pytest.fixture(autouse=True)
def no_kept_downloads():
    _release_notes._downloaded.clear()


def app(**kwargs) -> StoreApp:
    return StoreApp("r.a", "r", "a", KIND_DOCKER_APPS, "A", "3.2.0", "3", **kwargs)


async def test__the_store_notes_come_first():
    http = FakeHttp({API: json.dumps({"body": "- Downloaded"})})
    store = app(release_notes="- Store text", release_url=API)
    assert await release_notes(store, http) == "- Store text"


@pytest.mark.parametrize(
    ("reply", "notes"),
    [
        # GitHub, Gitea and Forgejo: the release's body
        (
            json.dumps({"tag_name": "v3.2.0", "body": "## Fixed\n- Maps\n"}),
            "## Fixed\n- Maps",
        ),
        # GitLab: its description
        (
            json.dumps({"tag_name": "v3.2.0", "description": "- From GitLab"}),
            "- From GitLab",
        ),
        # a raw text file, as it is
        (
            "## 3.2.0\n- Faster\n\n## 3.1.0\n- Older\n",
            "## 3.2.0\n- Faster\n\n## 3.1.0\n- Older",
        ),
    ],
)
async def test__else_the_notes_at_release_url(reply, notes):
    assert await release_notes(app(release_url=API), FakeHttp({API: reply})) == notes


@pytest.mark.parametrize(
    "pages",
    [
        {},  # not found
        {API: "<!DOCTYPE html><html>release page</html>"},  # a web page
        {API: json.dumps({"message": "Not Found"})},  # a reply without notes
        {API: "{not json"},
        {API: "   "},
    ],
)
async def test__no_notes_when_release_url_gives_none(pages):
    assert await release_notes(app(release_url=API), FakeHttp(pages)) is None


async def test__the_url_gets_the_store_version():
    url = "https://api.github.com/repos/o/r/releases/tags/v{version}"
    tagged = "https://api.github.com/repos/o/r/releases/tags/v3.2.0"
    http = FakeHttp({tagged: json.dumps({"body": "- For 3.2.0"})})
    assert await release_notes(app(release_url=url), http) == "- For 3.2.0"


async def test__nothing_without_notes_or_url():
    assert await release_notes(app(), FakeHttp({})) is None


async def test__a_download_is_kept_for_a_while():
    http = FakeHttp({API: "- First"})
    await release_notes(app(release_url=API), http)
    http.pages[API] = "- Second"
    assert await release_notes(app(release_url=API), http) == "- First"
