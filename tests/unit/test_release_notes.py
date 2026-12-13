"""Release notes of store updates: the store's notes, else the app's changelog
in the store, and the store's link."""

import pytest

from custom_components.docker_apps._release_notes import changelog_since, release_notes
from custom_components.docker_apps._store import KIND_DOCKER_APPS, StoreApp

CHANGELOG = """# Changelog

## Unreleased
- not out yet

## [3.2.0] - 2026-12-10
### Fixed
- Streams start faster

## 3.1.0 (package 2)
- Default country is now US

## 3.1.0
- First version
"""


@pytest.mark.parametrize(
    ("installed", "package", "latest", "latest_package", "expected"),
    [
        # a new package of the same version: its section only
        ("3.1.0", 1, "3.1.0", 2, ["3.1.0 (package 2)"]),
        # a new version: the sections between, deeper headings kept
        ("3.1.0", 1, "3.2.0", 3, ["[3.2.0]", "3.1.0 (package 2)"]),
        ("3.1.0", 2, "v3.2.0", 3, ["[3.2.0]"]),
        # never past the store's own version
        ("3.0.0", None, "3.1.0", 1, ["3.1.0"]),
        # an install without a version: the new version's notes
        (None, None, "3.2.0", 3, ["[3.2.0]"]),
        # nothing newer
        ("3.2.0", 3, "3.2.0", 3, []),
    ],
)
def test__changelog_sections_after_the_installed_version(
    installed, package, latest, latest_package, expected
):
    notes = changelog_since(CHANGELOG, installed, package, latest, latest_package)
    headings = [
        line[3:] for line in (notes or "").splitlines() if line.startswith("## ")
    ]
    assert headings == [
        f"{h}" + (" - 2026-12-10" if h == "[3.2.0]" else "") for h in expected
    ]
    if "[3.2.0]" in expected:
        assert "### Fixed\n- Streams start faster" in notes

    assert "Unreleased" not in (notes or "")


def test__changelog_without_versions_or_text_gives_no_notes():
    assert changelog_since(None, "1", None, "2", None) is None
    assert changelog_since("# Notes\n\nNothing here", "1", None, "2", None) is None


def app(**kwargs) -> StoreApp:
    return StoreApp(
        "r.a",
        "r",
        "a",
        KIND_DOCKER_APPS,
        "A",
        "3.2.0",
        "3",
        has_revision=True,
        **kwargs,
    )


def test__the_store_notes_come_first_then_the_changelog():
    link = "https://example.com/releases/3.2.0"
    assert release_notes(
        app(release_notes="- Store text", changelog=CHANGELOG, release_url=link),
        "3.1.0",
        2,
    ) == ("- Store text", link)
    notes, url = release_notes(app(changelog=CHANGELOG), "3.1.0", 2)
    assert notes.startswith("## [3.2.0]") and url is None
    assert release_notes(app(), "3.1.0", 2) == (None, None)
