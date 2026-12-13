"""Catalog cache: apps follow the configured repositories."""

# cspell:words Meine bigbeartechworld

import io
import tarfile

import pytest

from custom_components.docker_apps import catalog as catalog_module
from custom_components.docker_apps._store import StoreApp
from custom_components.docker_apps.catalog import (
    CATALOG_FORMAT,
    Catalog,
    CatalogError,
    Repository,
    async_fetch_repository,
    default_name,
)
from tests.unit.test_apps import MemoryStore

CASAOS = Repository("https://github.com/IceWhaleTech/CasaOS-AppStore", "casaos", "A")
TIPI = Repository("https://github.com/runtipi/runtipi-appstore", "runtipi", "B")


def app(repository: Repository, app_id: str) -> dict:
    return StoreApp(
        id=f"{repository.id}.{app_id}",
        repo_id=repository.id,
        app_id=app_id,
        kind=repository.kind,
        name=app_id,
        version="1",
        package_version="1",
    ).as_dict()


async def test__removed_repository_drops_its_apps(monkeypatch):
    monkeypatch.setattr(catalog_module, "Store", MemoryStore)
    catalog = Catalog(None, "entry", None)
    catalog._store.data = {
        "format": CATALOG_FORMAT,
        "repositories": {
            CASAOS.id: {
                "kind": "casaos",
                "etag": "a",
                "apps": [app(CASAOS, "jellyfin")],
            },
            TIPI.id: {"kind": "runtipi", "etag": "b", "apps": [app(TIPI, "whoami")]},
        },
    }

    await catalog.async_load([CASAOS, TIPI])
    assert len(catalog.apps) == 2

    await catalog.async_load([CASAOS])
    assert list(catalog.apps) == [f"{CASAOS.id}.jellyfin"]


async def test__repository_added_again_in_another_format_is_read_again(monkeypatch):
    """Removed and added again as another format: the cache of the old format
    (apps and ETag) is not used, so the next download isn't answered 304."""
    monkeypatch.setattr(catalog_module, "Store", MemoryStore)
    catalog = Catalog(None, "entry", None)
    catalog._store.data = {
        "format": CATALOG_FORMAT,
        "repositories": {CASAOS.id: {"kind": "casaos", "etag": "a", "apps": []}},
    }
    again = Repository(CASAOS.url, "docker_apps", "A")

    await catalog.async_load([again])

    assert catalog._etags == {}


COMPOSE = b"""name: whoami
services:
  whoami:
    image: traefik/whoami:v1.10
x-casaos:
  title: {en_US: Whoami}
"""


def casaos_archive(extra: dict[str, bytes] | None = None) -> bytes:
    buffer = io.BytesIO()
    files = {"store-main/Apps/whoami/docker-compose.yml": COMPOSE, **(extra or {})}
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))

    return buffer.getvalue()


class FakeResponse:
    """An HTTP response whose body arrives in small chunks, like a real download."""

    def __init__(self, body: bytes, status: int = 200):
        self.status = status
        self.headers = {}
        self.content = self
        self._body = body

    async def iter_chunked(self, size):
        for start in range(0, len(self._body), 100):
            yield self._body[start : start + 100]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class FakeSession:
    def __init__(self, body: bytes, missing: tuple[str, ...] = ()):
        self.body = body
        self.missing = missing
        self.urls = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        return FakeResponse(self.body, 404 if url.endswith(self.missing) else 200)


class FakeHass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


async def test__archive_is_read_in_full():
    apps, _, _ = await async_fetch_repository(
        FakeSession(casaos_archive()), FakeHass(), CASAOS
    )
    assert [a.app_id for a in apps] == ["whoami"]


async def test__casaos_store_is_read_from_its_release_zip():
    session = FakeSession(casaos_archive())
    await async_fetch_repository(session, FakeHass(), CASAOS)
    assert session.urls == [
        "https://github.com/IceWhaleTech/CasaOS-AppStore/releases/latest/download/main.zip"
    ]


async def test__store_without_release_zip_is_read_from_the_repository():
    session = FakeSession(casaos_archive(), missing=("main.zip",))
    apps, _, _ = await async_fetch_repository(session, FakeHass(), CASAOS)
    assert [a.app_id for a in apps] == ["whoami"]
    assert session.urls[-1].endswith("/tar.gz/HEAD")


async def test__removed_repository_is_explained():
    session = FakeSession(b"", missing=("main.zip", "HEAD"))
    with pytest.raises(CatalogError, match="removed, renamed or made private"):
        await async_fetch_repository(session, FakeHass(), CASAOS)


STORE_CONFIG = b"""{
  "version": 2,
  "store_id": "my-apps",
  "name": {"en_US": "My Apps", "de_DE": "Meine Apps"},
  "description": {"en_US": "Apps for home"},
  "maintainer": "someone"
}"""


async def test__casaos_store_gives_its_name_in_store_config():
    session = FakeSession(
        casaos_archive({"store-main/store-config.json": STORE_CONFIG})
    )
    apps, _, info = await async_fetch_repository(session, FakeHass(), CASAOS)
    assert [a.app_id for a in apps] == ["whoami"]
    assert info.name == "My Apps"
    assert info.text("name", "de") == "Meine Apps"
    assert info.text("name", "fr") == "My Apps"
    assert info.maintainer == "someone"


async def test__store_config_of_an_app_folder_is_no_store_name():
    session = FakeSession(
        casaos_archive({"store-main/Apps/whoami/store-config.json": STORE_CONFIG})
    )
    _, _, info = await async_fetch_repository(session, FakeHass(), CASAOS)
    assert info is None


async def test__catalog_shows_the_store_name_and_keeps_it(monkeypatch):
    monkeypatch.setattr(catalog_module, "Store", MemoryStore)
    session = FakeSession(
        casaos_archive({"store-main/store-config.json": STORE_CONFIG})
    )
    catalog = Catalog(FakeHass(), "entry", session)
    await catalog.async_load([CASAOS, TIPI])
    assert catalog.name(CASAOS.id) == "A"
    await catalog.async_refresh()
    assert catalog.name(CASAOS.id, "de-DE") == "Meine Apps"
    # a repository without a name file keeps the one it was added with
    assert catalog.name(TIPI.id) == "B"
    # cached: after a restart the name is there before any download
    reloaded = Catalog(FakeHass(), "entry", session)
    reloaded._store = catalog._store
    await reloaded.async_load([CASAOS, TIPI])
    assert reloaded.name(CASAOS.id) == "My Apps"


def test__default_name_is_owner_and_repository():
    assert default_name("https://github.com/bigbeartechworld/big-bear-casaos") == (
        "bigbeartechworld/big-bear-casaos"
    )
    assert default_name("https://example.com/stores/apps.zip") == "apps.zip"


async def test__broken_archive_is_a_repository_error():
    with pytest.raises(CatalogError, match="broken archive"):
        await async_fetch_repository(
            FakeSession(casaos_archive()[:-40]), FakeHass(), CASAOS
        )
