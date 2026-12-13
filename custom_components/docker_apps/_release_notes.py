"""What's new in a store update, from the app's store only:

* `release_notes` in the app's `x-docker-apps`, else
* the sections of the app's CHANGELOG.md in its store after the installed
  version;
* and `release_url`, a page to read more.

Nothing is fetched: the notes come with the store's download.
"""

from __future__ import annotations

import re

from ._store import StoreApp, compare_releases

MAX_NOTES = 32 * 1024

# a heading of a changelog section: "## 3.1.0", "## [3.1.0] - 2026-12-01",
# "## v3.1.0 (package 2)"
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_SECTION_VERSION = re.compile(r"^\W*(v?\d+(?:\.\d+)*)")
_SECTION_PACKAGE = re.compile(r"\b(?:package|revision)\s+(\d+)", re.IGNORECASE)


def release_notes(
    app: StoreApp, installed: str | None, installed_package: int | None
) -> tuple[str | None, str | None]:
    """(notes, link) of the update from the installed version to the store's app."""
    latest_package = (
        int(app.package_version)
        if app.has_revision and str(app.package_version).isdigit()
        else None
    )
    notes = app.release_notes or changelog_since(
        app.changelog, installed, installed_package, app.version, latest_package
    )
    return notes, app.release_url


def changelog_since(
    text: str | None,
    installed: str | None,
    installed_package: int | None,
    latest: str | None,
    latest_package: int | None,
) -> str | None:
    """The sections of a changelog newer than the installed version, up to the
    latest one, as they are in the file. A section of the same version with a
    package number counts by that number: "## 3.1.0 (package 2)"."""
    if not text or not latest:
        return None

    def wanted(version: str, package: int | None) -> bool:
        if (compare_releases(version, latest) or 0) > 0:
            return False  # newer than the store's: not released yet

        if (
            compare_releases(version, latest) == 0
            and package is not None
            and latest_package is not None
            and package > latest_package
        ):
            return False

        order = compare_releases(version, installed)
        if order is None:
            # an install without a version: the notes of the new version only
            return compare_releases(version, latest) == 0

        if order:
            return order > 0

        return (
            package is not None
            and installed_package is not None
            and package > installed_package
        )

    sections: list[str] = []
    level = None  # the heading level of the versions
    keep = False
    for line in text.splitlines():
        if heading := _HEADING.match(line):
            depth = len(heading[1])
            version = _SECTION_VERSION.match(heading[2])
            if version and level in (None, depth):
                level = depth
                package = _SECTION_PACKAGE.search(heading[2])
                keep = wanted(version[1], int(package[1]) if package else None)
                if keep:
                    sections.append(line)

                continue

            if level is not None and depth <= level:
                keep = False  # "## Unreleased", or a heading above the versions

        if keep:
            sections[-1] += "\n" + line

    notes = "\n\n".join(s.strip() for s in sections)
    return notes[:MAX_NOTES] or None
