"""AppManager with a fake Docker engine, a fake registry and real files in tmp_path."""

# cspell:words btrfs resolv

import os
from types import SimpleNamespace

import pytest

from custom_components.docker_apps import apps as apps_module
from custom_components.docker_apps._compose import load_model
from custom_components.docker_apps._models import LABEL_PROJECT
from custom_components.docker_apps._registry import RegistryError
from custom_components.docker_apps._docker_client import DockerError
from custom_components.docker_apps.apps import (
    AppError,
    AppManager,
    UpdateKeptError,
    own_container_id,
)
from tests.fake_docker import FakeDocker, FakeRegistry

COMPOSE = """\
name: immich
services:
  immich-server:
    container_name: immich_server
    # keep this comment
    image: ghcr.io/immich-app/immich-server:${IMMICH_VERSION:-release}
    ports:
      - "2283:2283"
    depends_on:
      - redis
      - database
  immich-machine-learning:
    image: ghcr.io/immich-app/immich-machine-learning:${IMMICH_VERSION:-release}-rknn
  redis:
    image: docker.io/valkey/valkey:8.0
  database:
    image: postgres:16.4
"""
ENV = "IMMICH_VERSION=v2.1.0\nDB_PASSWORD=secret\n"

TAGS = {
    "ghcr.io/immich-app/immich-server": ["v2.0.0", "v2.1.0", "v2.2.0", "release"],
    "ghcr.io/immich-app/immich-machine-learning": [
        "v2.1.0-rknn",
        "v2.2.0-rknn",
        "v2.2.0",
    ],
    "docker.io/valkey/valkey": ["8.0", "8.1"],
    "postgres": ["16.4", "16.6", "17.0"],
}


class MemoryStore:
    def __init__(self, *args, **kwargs):
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


class FakeResponse:
    def __init__(self, status, text):
        self.status = status
        self._text = text

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeHttp:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages

    def get(self, url, **kwargs):
        return (
            FakeResponse(200, self.pages[url])
            if url in self.pages
            else FakeResponse(404, "")
        )


def tracked(manager, data):
    return {
        s
        for s, (_, is_tracked) in manager.service_images("immich", data).items()
        if is_tracked
    }


def fake_hass():
    async def run(func, *args):
        return func(*args)

    return SimpleNamespace(
        async_add_executor_job=run, config=SimpleNamespace(time_zone="Europe/Sofia")
    )


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "immich"
    folder.mkdir()
    (folder / "compose.yaml").write_text(COMPOSE, encoding="utf-8", newline="\n")
    (folder / ".env").write_text(ENV, encoding="utf-8", newline="\n")
    return folder.as_posix()


@pytest.fixture
async def setup(project, monkeypatch):
    monkeypatch.setattr(apps_module, "Store", MemoryStore)
    docker = FakeDocker()
    manager = AppManager(
        fake_hass(),
        "entry",
        docker,
        FakeRegistry(TAGS),
        "/apps",
        "/data",
        http=FakeHttp({}),
    )
    await manager.async_setup()
    model = load_model(
        "immich",
        project,
        {f"{project}/compose.yaml": COMPOSE},
        ENV,
        f"{project}/.env",
    )
    await manager.engine.async_up(model)
    data = await docker.async_fetch()
    return manager, docker, data


async def test__untracked_images_should_default_to_databases(setup):
    manager, _, data = setup
    assert tracked(manager, data) == {"immich-server", "immich-machine-learning"}


async def test__untracked_images_can_be_extended(setup):
    manager, _, data = setup
    manager.untracked = [*manager.untracked, "machine-learning"]
    assert tracked(manager, data) == {"immich-server"}


async def test__per_app_services_override_the_global_list(setup):
    manager, _, data = setup
    await manager.async_configure(
        "immich", managed=True, services=["immich-server", "redis"]
    )
    assert tracked(manager, data) == {"immich-server", "redis"}


async def test__check_updates_only_for_managed_apps(setup):
    manager, _, data = setup
    assert await manager.async_check_updates(data, {}) == {}

    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]
    assert update.installed_version == "v2.1.0"
    assert update.latest_version == "v2.2.0"
    assert update.has_update
    assert {s.service for s in update.targets} == {
        "immich-server",
        "immich-machine-learning",
    }
    redis = next(s for s in update.services if s.service == "redis")
    assert not redis.tracked and redis.latest == "8.1"


async def test__skipped_untracked_version_is_hidden_until_a_newer_one(setup):
    manager, _, data = setup
    await manager.async_configure("immich", managed=True)
    await manager.async_skip("immich", {"redis": "8.1"})
    update = (await manager.async_check_updates(data, {}))["immich"]
    redis = next(s for s in update.services if s.service == "redis")
    assert not redis.has_update
    assert update.has_update  # the app update itself is not skipped

    await manager.async_skip("immich", {"redis": "8.0"})
    update = (await manager.async_check_updates(data, {}))["immich"]
    redis = next(s for s in update.services if s.service == "redis")
    assert redis.latest == "8.1"


async def test__untracked_image_that_fails_does_not_fail_the_check(setup, monkeypatch):
    manager, _, data = setup
    registry = manager.registry
    tags = registry.async_tags

    async def postgres_fails(image):
        if image.startswith("postgres"):
            raise RegistryError("GET .../tags/list: 404")
        return await tags(image)

    monkeypatch.setattr(registry, "async_tags", postgres_fails)
    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]
    assert update.error is None
    assert update.latest_version == "v2.2.0"

    await manager.async_configure("immich", services=["immich-server", "database"])
    update = (await manager.async_check_updates(data, {}))["immich"]
    assert "database" in update.error and update.latest_version == "v2.2.0"


async def test__update_should_edit_env_once_back_up_and_recreate(setup, project):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]
    docker.calls.clear()

    await manager.async_update(data.apps["immich"], update, data)

    env = open(f"{project}/.env", encoding="utf-8").read()
    assert "IMMICH_VERSION=v2.2.0\n" in env
    assert "DB_PASSWORD=secret" in env
    assert open(f"{project}/compose.yaml", encoding="utf-8").read() == COMPOSE
    assert ("pull", "ghcr.io/immich-app/immich-server:v2.2.0") in docker.calls
    assert ("create", "immich_server-docker-apps-new") in docker.calls
    assert ("rename", "immich_server") in docker.calls
    assert ("create", "immich-redis-1") not in docker.calls
    history = manager.get("immich").history
    assert history[0]["version"] == "v2.1.0"
    assert (
        "IMMICH_VERSION=v2.1.0"
        in open(f"{history[0]['dir']}/.env", encoding="utf-8").read()
    )


async def test__rollback_should_restore_files(setup, project):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]
    await manager.async_update(data.apps["immich"], update, data)

    # edited by hand after the update
    env = f"{project}/.env"
    with open(env, "a", encoding="utf-8") as file:
        file.write("MINE=1\n")

    data = await docker.async_fetch()
    restored = manager.get("immich").history[0]["dir"]
    assert os.path.isdir(restored)
    await manager.async_rollback(data.apps["immich"], "v2.1.0", data, "v2.2.0")
    assert "IMMICH_VERSION=v2.1.0\n" in open(env, encoding="utf-8").read()
    # the version before the rollback, with the edit, is a backup to go forward to
    history = manager.get("immich").history
    assert [h["version"] for h in history] == ["v2.2.0"]
    assert not os.path.exists(restored)  # in use again: no folder left behind

    data = await docker.async_fetch()
    await manager.async_rollback(data.apps["immich"], "v2.2.0", data)
    assert "MINE=1" in open(env, encoding="utf-8").read()


async def test__rollback_to_the_oldest_of_full_history(setup, project):
    manager, docker, data = setup
    app = data.apps["immich"]
    for version in [f"v{i}" for i in range(1, apps_module.HISTORY_KEEP + 1)]:
        with open(f"{project}/.env", "w", encoding="utf-8") as file:
            file.write(f"IMMICH_VERSION={version}\n")
        await manager._async_backup(
            app, [*app.config_files, f"{project}/.env"], version
        )
    with open(f"{project}/.env", "w", encoding="utf-8") as file:
        file.write("IMMICH_VERSION=v4\n")

    await manager.async_rollback(app, "v1", data, "v4")
    assert open(f"{project}/.env", encoding="utf-8").read() == "IMMICH_VERSION=v1\n"


async def test__failed_rollback_stays_on_the_version_it_had(
    setup, project, monkeypatch
):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]
    await manager.async_update(data.apps["immich"], update, data)
    data = await docker.async_fetch()
    apply = manager._async_apply
    calls = []

    async def first_apply_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:  # the earlier version doesn't come up
            raise DockerError(500, "port is already allocated")
        await apply(*args, **kwargs)

    monkeypatch.setattr(manager, "_async_apply", first_apply_fails)
    with pytest.raises(AppError, match="stays on the version it had"):
        await manager.async_rollback(data.apps["immich"], "v2.1.0", data, "v2.2.0")
    assert "IMMICH_VERSION=v2.2.0" in open(f"{project}/.env", encoding="utf-8").read()
    # the backup of the earlier version is still there to try again
    history = manager.get("immich").history
    assert "v2.1.0" in [h["version"] for h in history]
    assert all(os.path.isdir(h["dir"]) for h in history)


async def test__failed_pull_should_roll_back(setup, project, monkeypatch):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]

    async def pull_fails(*args, **kwargs):
        raise DockerError(404, "The image does not exist")

    monkeypatch.setattr(manager.engine, "async_pull", pull_fails)
    with pytest.raises(AppError, match="rolled back"):
        await manager.async_update(data.apps["immich"], update, data)
    assert "IMMICH_VERSION=v2.1.0\n" in open(f"{project}/.env", encoding="utf-8").read()


async def test__failed_restore_keeps_the_backup_and_both_errors(
    setup, project, monkeypatch
):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]

    async def apply_fails(*args, **kwargs):
        raise DockerError(500, "port is already allocated")

    async def pull_fails(*args, **kwargs):
        raise DockerError(404, "The image does not exist")

    monkeypatch.setattr(manager.engine, "async_pull", pull_fails)
    apply = manager._async_apply

    async def restore_fails(app_key, model, data, pull, **kwargs):
        if not pull:  # putting back the backup
            await apply_fails()
        await apply(app_key, model, data, pull, **kwargs)

    monkeypatch.setattr(manager, "_async_apply", restore_fails)
    with pytest.raises(UpdateKeptError) as err:
        await manager.async_update(data.apps["immich"], update, data)
    assert "The image does not exist" in str(err.value)
    assert "Putting back v2.1.0 failed too" in str(err.value)
    assert "already allocated" in str(err.value)
    # still there, to roll back to once the cause is fixed
    assert manager.history_versions("immich") == ["v2.1.0"]


@pytest.mark.parametrize("keeps_data", [True, False])
async def test__failed_health_after_start_rolls_back_only_apps_without_data(
    setup, project, monkeypatch, keeps_data
):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    update = (await manager.async_check_updates(data, {}))["immich"]

    async def unhealthy(_project):
        raise AppError("immich-server is unhealthy")

    monkeypatch.setattr(manager, "_async_wait_healthy", unhealthy)
    if keeps_data:
        # the new version may have migrated its data: it stays
        path = f"{project}/compose.yaml"
        with open(path, encoding="utf-8") as file:
            text = file.read()
        with open(path, "w", encoding="utf-8") as file:
            file.write(
                text.replace(
                    '      - "2283:2283"\n',
                    '      - "2283:2283"\n    volumes:\n      - ./upload:/data\n',
                )
            )
        with pytest.raises(UpdateKeptError, match="was not rolled back"):
            await manager.async_update(data.apps["immich"], update, data)
        assert (
            "IMMICH_VERSION=v2.2.0" in open(f"{project}/.env", encoding="utf-8").read()
        )
        assert manager.get("immich").history  # to roll back to by hand
    else:
        # nothing written anywhere: going back is always safe
        with pytest.raises(AppError, match="rolled back"):
            await manager.async_update(data.apps["immich"], update, data)
        assert (
            "IMMICH_VERSION=v2.1.0" in open(f"{project}/.env", encoding="utf-8").read()
        )


async def test__update_leaves_the_other_services_alone(setup, project):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    database = next(
        c for c in docker.containers.values() if "database" in c["Names"][0]
    )
    # containers made by docker compose have another config hash
    database["Labels"]["com.docker.compose.config-hash"] = "from-docker-compose"
    update = (await manager.async_check_updates(data, {}))["immich"]
    docker.calls.clear()
    await manager.async_update(data.apps["immich"], update, data)
    assert database["Id"] in docker.containers  # not recreated
    assert ("pull", "postgres:16.4") not in docker.calls


async def test__undoing_an_update_leaves_the_other_services_alone(
    setup, project, monkeypatch
):
    manager, docker, data = setup
    await manager.async_configure("immich", managed=True)
    database = next(
        c for c in docker.containers.values() if "database" in c["Names"][0]
    )
    database["Labels"]["com.docker.compose.config-hash"] = "from-docker-compose"
    update = (await manager.async_check_updates(data, {}))["immich"]

    async def unhealthy(_project):
        raise AppError("immich-server is unhealthy")

    monkeypatch.setattr(manager, "_async_wait_healthy", unhealthy)
    with pytest.raises(AppError, match="rolled back"):
        await manager.async_update(data.apps["immich"], update, data)
    assert database["Id"] in docker.containers  # not recreated either way


async def test__update_single_untracked_service(setup, project):
    manager, _, data = setup
    changes = await manager.async_update_services(
        data.apps["immich"], ["redis"], None, data
    )
    assert changes == {"redis": "8.1"}
    assert (
        "image: docker.io/valkey/valkey:8.1\n"
        in open(f"{project}/compose.yaml", encoding="utf-8").read()
    )
    assert (
        "# keep this comment"
        in open(f"{project}/compose.yaml", encoding="utf-8").read()
    )
    # the backup is named after the tag before, so it can be rolled back to
    assert manager.history_versions("immich") == ["redis 8.0"]


UPSTREAM = "https://example.com/{version}/docker-compose.yml"


async def test__upstream_should_include_required_service(setup):
    manager, _, data = setup
    manager.http = FakeHttp(
        {
            "https://example.com/v2.2.0/docker-compose.yml": (
                "services:\n  immich-server:\n    image: ghcr.io/immich-app/immich-server:${IMMICH_VERSION}\n"
                "  redis:\n    image: docker.io/valkey/valkey:8.1\n  database:\n    image: postgres:16.4\n"
            )
        }
    )
    await manager.async_configure("immich", managed=True, upstream=UPSTREAM)
    update = (await manager.async_check_updates(data, {}))["immich"]
    redis = next(s for s in update.services if s.service == "redis")
    assert redis.required and redis.latest == "8.1"
    assert "redis" in {s.service for s in update.targets}
    assert update.blocked is None


async def test__upstream_database_major_should_hold_the_update(setup):
    manager, _, data = setup
    manager.http = FakeHttp(
        {
            "https://example.com/v2.2.0/docker-compose.yml": "services:\n  database:\n    image: postgres:17.0\n"
        }
    )
    await manager.async_configure(
        "immich", managed=True, upstream=UPSTREAM, allow_db_minor=True
    )
    update = (await manager.async_check_updates(data, {}))["immich"]
    assert update.blocked and "postgres:17.0" in update.blocked
    assert update.has_update
    with pytest.raises(AppError, match="database upgrade"):
        await manager.async_update(data.apps["immich"], update, data)


async def test__upstream_database_minor_needs_permission(setup):
    manager, _, data = setup
    manager.http = FakeHttp(
        {
            "https://example.com/v2.2.0/docker-compose.yml": "services:\n  database:\n    image: postgres:16.6\n"
        }
    )
    await manager.async_configure("immich", managed=True, upstream=UPSTREAM)
    assert (await manager.async_check_updates(data, {}))["immich"].blocked

    await manager.async_configure("immich", allow_db_minor=True)
    update = (await manager.async_check_updates(data, {}))["immich"]
    assert update.blocked is None
    assert "database" in {s.service for s in update.targets}


async def test__stop_is_refused_for_own_app(setup):
    manager, _, data = setup
    manager.self_container_id = data.app_containers("immich")[0].id
    with pytest.raises(AppError):
        await manager.async_app_action("immich", data, "stop")


async def test__restart_of_own_app_restarts_home_assistant_last(setup):
    manager, docker, data = setup
    # valkey starts before the server, which needs it: here it is Home Assistant
    own = next(c for c in data.app_containers("immich") if c.service == "redis")
    manager.self_container_id = own.id
    docker.calls.clear()
    await manager.async_app_action("immich", data, "restart")
    restarted = [name for action, name in docker.calls if action == "restart"]
    assert len(restarted) == 4
    assert restarted[-1] == own.name


async def test__home_assistant_app_changes_alone(setup):
    manager, _, _ = setup
    manager.self_inspect = {"Config": {"Labels": {LABEL_PROJECT: "homeassistant"}}}

    async with manager._operation("immich", "update"):
        with pytest.raises(AppError, match="immich still changing"):
            async with manager._operation("homeassistant", "update"):
                pass
        async with manager._operation("jellyfin", "update"):
            pass  # other apps run side by side

    async with manager._operation("homeassistant", "update"):
        with pytest.raises(AppError, match="Home Assistant is updating"):
            async with manager._operation("immich", "update"):
                pass


async def test__files_outside_mounts_are_refused(setup):
    manager, _, data = setup
    from custom_components.docker_apps._paths import PathMap

    manager.paths = PathMap([("/somewhere", "/elsewhere")])
    assert not manager.can_edit(data.apps["immich"])
    with pytest.raises(AppError, match="not mounted"):
        manager.local_path(data.apps["immich"].working_dir)


ID = "73d3d60faa44735897cbf1c0ac1bf78116aa1e9eb88532e59b4055e3aa9fae34"


@pytest.mark.parametrize(
    "root",
    [
        "/var/lib/docker/containers",  # default data root
        "/srv/docker-engine/containers",  # custom data root
    ],
)
def test__own_container_id_should_find_the_id(tmp_path, root):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        f"2088 2076 0:38 {root}/{ID}/resolv.conf /etc/resolv.conf rw - btrfs x rw\n"
        f"2089 2076 0:38 {root}/{ID}/hostname /etc/hostname rw - btrfs x rw\n",
        encoding="utf-8",
    )
    assert own_container_id(str(mountinfo)) == ID


def test__own_container_id_outside_a_container(tmp_path):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("22 1 0:21 / /proc rw - proc proc rw\n", encoding="utf-8")
    assert own_container_id(str(mountinfo)) is None
    assert own_container_id(str(tmp_path / "missing")) is None


@pytest.mark.parametrize(
    "path",
    [
        "/etc",
        "/srv/../etc",
        "//etc",
        "/./proc",
        "/dev/ttyUSB0",
        "/var/run/docker.sock",
        "/boot",
        "/root/.ssh",
        "/usr/bin",
        "/lib64",
        "/",
        "",
    ],
)
def test__system_paths_are_found_however_they_are_written(path):
    assert apps_module.system_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "/devices",
        "/development/app",
        "/srv/run",
        "/running-data",
        "/etcetera",
        "/mnt/media",
    ],
)
def test__folders_that_only_look_like_system_paths_are_fine(path):
    assert not apps_module.system_path(path)
