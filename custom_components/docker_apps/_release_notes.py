"""What's new in a store update: `release_notes` in the app's `x-docker-apps`,
else the notes read from its `release_url`. That is a release of a git host's API,
such as https://api.github.com/repos/OWNER/NAME/releases/tags/{version} (its
`body`, or GitLab's `description`), or a raw text file such as a CHANGELOG.md.
`{version}` is the store's version of the app.

A download that fails, or gives a web page, only leaves the notes out: the update
is the same without them.
"""

from __future__ import annotations

import json
import time

import aiohttp

from ._store import StoreApp
from .const import _LOGGER

MAX_NOTES = 32 * 1024
_TIMEOUT = aiohttp.ClientTimeout(total=15)
_KEEP = 3600  # seconds a download is kept: update checks can come often
_ACCEPT = "application/json, text/plain;q=0.9, */*;q=0.1"

# url -> (notes or None, when they were read)
_downloaded: dict[str, tuple[str | None, float]] = {}


async def release_notes(
    app: StoreApp, http: aiohttp.ClientSession | None = None
) -> str | None:
    """The release notes of the store's app."""
    if app.release_notes:
        return app.release_notes

    if app.release_url:
        # {version}: the store's version, so the notes match what is installed
        url = app.release_url.replace("{version}", app.version or "")
        return await _async_download(url, http)

    return None


async def _async_download(url: str, http: aiohttp.ClientSession | None) -> str | None:
    """The notes at a URL; None when they can't be read."""
    if http is None:
        return None

    if (kept := _downloaded.get(url)) and time.monotonic() - kept[1] < _KEEP:
        return kept[0]

    notes = None
    try:
        async with http.get(url, timeout=_TIMEOUT, headers={"Accept": _ACCEPT}) as resp:
            if resp.status >= 400:
                raise ValueError(f"HTTP {resp.status}")

            body = await resp.text()

        notes = _notes(body)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Release notes at %s not read: %s", url, err)

    _downloaded[url] = (notes, time.monotonic())
    return notes


def _notes(body: str) -> str | None:
    """The notes of a release (JSON), or a text as it is."""
    text = body.strip()
    if text[:1] == "{":
        release = json.loads(text)
        text = str(release.get("body") or release.get("description") or "").strip()
    elif text[:1] == "<":
        raise ValueError("a web page, not notes")

    return text[:MAX_NOTES] or None
