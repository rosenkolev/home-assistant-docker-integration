"""Install and package-update a store app into tmp_path with a fake engine."""

# cspell:words Тест

import asyncio
import json
import os
import socket

import pytest

from custom_components.docker_apps import apps as apps_module
from custom_components.docker_apps._docker_client import DockerError
from custom_components.docker_apps._paths import PathMap, remove_tree
from custom_components.docker_apps._store import parse_runtipi
from custom_components.docker_apps.apps import (
    AppError,
    AppManager,
    HostAccessError,
    fixed_container_names,
    host_ports_in_use,
)
from tests.fake_docker import FakeDocker, FakeRegistry
from tests.unit.test_apps import MemoryStore, fake_hass

CONFIG = {
    "name": "Whoami",
    "id": "whoami",
    "port": 8099,
    "tipi_version": 3,
    "version": "1.10.0",
    "form_fields": [
        {"type": "random", "label": "SECRET", "env_variable": "SECRET", "min": 20}
    ],
}
COMPOSE = """
services:
  whoami:
    image: traefik/whoami:v1.10.0
    ports:
      - ${APP_PORT}:80
    environment:
      SECRET: ${SECRET}
    volumes:
      - ${APP_DATA_DIR}/data:/data
"""


def store_app(version: str, tipi: int):
    config = {**CONFIG, "version": version, "tipi_version": tipi}
    return parse_runtipi(
        json.dumps(config), COMPOSE.replace("v1.10.0", f"v{version}"), None, "tipi"
    )


@pytest.fixture
async def manager(tmp_path, monkeypatch):
    monkeypatch.setattr(apps_module, "Store", MemoryStore)
    docker = FakeDocker()
    root = tmp_path.as_posix()
    manager = AppManager(
        fake_hass(), "entry", docker, FakeRegistry(), f"{root}/apps", f"{root}/data"
    )
    await manager.async_setup()
    return manager


async def test__install_writes_files_and_starts_containers(manager, tmp_path):
    data = await manager.client.async_fetch()
    key = await manager.async_install_store_app(store_app("1.10.0", 3), data=data)

    assert key == "whoami"
    folder = tmp_path / "apps" / "whoami"
    env = (folder / ".env").read_text(encoding="utf-8")
    assert "APP_PORT=8099" in env
    secret = next(
        line.split("=", 1)[1] for line in env.splitlines() if line.startswith("SECRET=")
    )
    assert len(secret) >= 20
    assert (folder / "compose.override.yaml").exists()
    assert (folder / ".docker-apps" / "manifest.json").exists()

    container = next(iter(manager.client.containers.values()))
    assert container["State"] == "running"
    assert container["Labels"]["com.docker.compose.project"] == "whoami"
    settings = manager.get("whoami")
    assert settings.managed and settings.store["package_version"] == "3"


async def test__install_makes_the_data_folders_for_the_app_user(tmp_path, monkeypatch):
    # host paths as on Linux (a Windows drive colon would split the volume)
    monkeypatch.setattr(apps_module, "Store", MemoryStore)
    manager = AppManager(
        fake_hass(), "entry", FakeDocker(), FakeRegistry(), "/srv/apps", "/srv/data"
    )
    await manager.async_setup()
    manager.paths = PathMap([("/srv", tmp_path.as_posix())])
    owned, modes = [], {}
    monkeypatch.setattr(apps_module, "set_owner", lambda p, o: owned.append((p, o)))
    real_chmod = apps_module.os.chmod
    monkeypatch.setattr(
        apps_module.os,
        "chmod",
        lambda p, m: (
            modes.__setitem__(str(p).replace("\\", "/"), m) or real_chmod(p, m)
        ),
    )
    manager.owner = (1000, 1000)
    await manager.async_install_store_app(
        store_app("1.10.0", 3), data=await manager.client.async_fetch()
    )
    root = (tmp_path / "data" / "whoami").as_posix()
    # Docker would make them root's: an app running as 1000 couldn't write
    assert (tmp_path / "data" / "whoami" / "data").is_dir()
    assert modes[root] == 0o775 and modes[f"{root}/data"] == 0o777
    assert {o for _, o in owned} == {(1000, 1000)}


@pytest.mark.parametrize(
    ("name", "error"),
    [("!!!", "Latin letters"), ("Тест", "Latin letters"), ("a" * 64, "too long")],
)
async def test__a_name_that_cant_be_a_folder_is_refused(manager, name, error):
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(store_app("1.10.0", 3), data, name=name)
    assert error in ports["name_error"]
    with pytest.raises(AppError, match=error):
        await manager.async_install_store_app(
            store_app("1.10.0", 3), app_key=name, data=data
        )

    assert not manager.client.containers


async def test__two_installs_of_one_name_at_once_install_it_once(manager, tmp_path):
    data = await manager.client.async_fetch()
    results = await asyncio.gather(
        manager.async_install_store_app(store_app("1.10.0", 3), data=data),
        manager.async_install_store_app(store_app("1.10.0", 3), data=data),
        return_exceptions=True,
    )
    assert results[0] == "whoami"
    assert isinstance(results[1], AppError) and "already installed" in str(results[1])
    assert len(manager.client.containers) == 1


async def test__install_refuses_missing_required_values(manager, tmp_path):
    fields = [
        *CONFIG["form_fields"],
        {"type": "text", "label": "Admin", "env_variable": "ADMIN", "required": True},
    ]
    app = parse_runtipi(
        json.dumps({**CONFIG, "form_fields": fields}), COMPOSE, None, "tipi"
    )
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match="needs a value for: Admin"):
        await manager.async_install_store_app(app, data=data, values={"ADMIN": " "})

    assert not (tmp_path / "apps" / "whoami").exists()
    await manager.async_install_store_app(app, data=data, values={"ADMIN": "me"})


async def test__install_copies_the_data_folder_but_keeps_user_files(manager, tmp_path):
    app = store_app("1.10.0", 3)
    app.files = {"config.yaml": "new", "users.yml.template": "secret: {{SECRET}}"}
    data_dir = tmp_path / "data" / "whoami" / "data"

    await manager.async_install_store_app(app, data=await manager.client.async_fetch())
    env = (tmp_path / "apps" / "whoami" / ".env").read_text(encoding="utf-8")
    secret = next(line[7:] for line in env.splitlines() if line.startswith("SECRET="))
    assert (data_dir / "users.yml").read_text(encoding="utf-8") == f"secret: {secret}"
    assert (data_dir / "config.yaml").read_text(encoding="utf-8") == "new"

    # the user changes the config; a reinstall keeps the change
    (data_dir / "config.yaml").write_text("mine", encoding="utf-8")
    manager.client.containers.clear()
    await manager.async_install_store_app(app, data=await manager.client.async_fetch())
    assert (data_dir / "config.yaml").read_text(encoding="utf-8") == "mine"


async def test__a_script_in_the_data_folder_is_executable(
    manager, tmp_path, monkeypatch
):
    # Windows has no execute bit: the modes asked for are checked
    modes = {}
    chmod = os.chmod

    def record(path, mode):
        modes[os.path.basename(path)] = mode
        chmod(path, mode)

    monkeypatch.setattr(os, "chmod", record)
    app = store_app("1.10.0", 3)
    # as Runtipi's Mosquitto runs it as its command
    app.files = {"scripts/setup.sh": "#!/bin/sh\necho ok\n", "config.yaml": "a: 1"}
    await manager.async_install_store_app(app, data=await manager.client.async_fetch())
    assert modes["setup.sh"] == 0o777
    assert modes["config.yaml"] == 0o666


async def test__package_update_keeps_secrets_and_override(manager, tmp_path):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    folder = tmp_path / "apps" / "whoami"
    before = (folder / ".env").read_text(encoding="utf-8")
    (folder / "compose.override.yaml").write_text(
        "services:\n  whoami:\n    restart: always\n", encoding="utf-8"
    )

    data = await manager.client.async_fetch()
    new = store_app("1.11.0", 4)
    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
    assert update.has_update and update.latest_version == "1.11.0"

    await manager.async_update(data.apps["whoami"], update, data)
    after = (folder / ".env").read_text(encoding="utf-8")

    def secret(text):
        return [x for x in text.splitlines() if x.startswith("SECRET=")]

    assert secret(before) == secret(after)
    assert "restart: always" in (folder / "compose.override.yaml").read_text(
        encoding="utf-8"
    )
    assert "traefik/whoami:v1.11.0" in (folder / "compose.yaml").read_text(
        encoding="utf-8"
    )
    container = next(iter(manager.client.containers.values()))
    assert container["Image"] == "traefik/whoami:v1.11.0"
    assert container["HostConfig"]["RestartPolicy"] == {"Name": "always"}
    assert manager.get("whoami").history[0]["version"] == "1.10.0"


async def test__packages_of_one_version_have_backups_of_their_own(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    for tipi in (4, 5):
        data = await manager.client.async_fetch()
        new = store_app("1.10.0", tipi)
        update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
        assert update.latest_version == f"1.10.0 (package {tipi})"
        await manager.async_update(data.apps["whoami"], update, data)

    # the backup of package 4 is not taken for the one of package 3
    assert manager.history_versions("whoami") == ["1.10.0 (package 4)", "1.10.0"]
    data = await manager.client.async_fetch()
    await manager.async_rollback(data.apps["whoami"], "1.10.0", data)
    assert manager.get("whoami").store["package_version"] == "3"


async def test__install_refuses_port_conflicts(manager):
    manager.client.add_container(
        "other", "nginx", ports=[{"PrivatePort": 80, "PublicPort": 8099, "Type": "tcp"}]
    )
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match="8099"):
        await manager.async_install_store_app(store_app("1.10.0", 3), data=data)


def named_app(version: str, tipi: int):
    """The app with a fixed container name, as many store apps have."""
    config = {**CONFIG, "version": version, "tipi_version": tipi}
    compose = COMPOSE.replace("v1.10.0", f"v{version}").replace(
        "    image:", "    container_name: whoami-web\n    image:"
    )
    return parse_runtipi(json.dumps(config), compose, None, "tipi")


async def test__install_refuses_a_container_name_in_use(manager, tmp_path):
    # a test container run by hand with the app's name
    manager.client.add_container("whoami-web", "whoami:test")
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match=r"whoami-web \(image whoami:test\)"):
        await manager.async_install_store_app(named_app("1.10.0", 3), data=data)

    assert not (tmp_path / "apps" / "whoami").exists()
    assert len(manager.client.containers) == 1


async def test__update_refuses_a_container_name_in_use_before_any_change(
    manager, tmp_path
):
    await manager.async_install_store_app(
        store_app("1.10.0", 3), data=await manager.client.async_fetch()
    )
    compose = (tmp_path / "apps" / "whoami" / "compose.yaml").read_text("utf-8")
    manager.client.add_container("whoami-web", "nginx", project="web", service="web")
    data = await manager.client.async_fetch()
    new = named_app("1.11.0", 4)
    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]

    with pytest.raises(AppError, match=r"whoami-web \(image nginx, app web\)"):
        await manager.async_update(data.apps["whoami"], update, data)

    assert (tmp_path / "apps" / "whoami" / "compose.yaml").read_text("utf-8") == compose
    assert not manager.get("whoami").history


async def test__update_of_an_app_with_fixed_names_recreates_its_own(manager):
    await manager.async_install_store_app(
        named_app("1.10.0", 3), data=await manager.client.async_fetch()
    )
    data = await manager.client.async_fetch()
    new = named_app("1.11.0", 4)
    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
    await manager.async_update(data.apps["whoami"], update, data)
    (container,) = manager.client.containers.values()
    assert container["Names"] == ["/whoami-web"]
    assert container["Image"] == "traefik/whoami:v1.11.0"


def test__fixed_names_skip_services_that_are_off():
    compose = {
        "services": {
            "web": {"container_name": "web"},
            "tools": {"container_name": "tools", "profiles": ["tools"]},
            "extra": {"container_name": "extra"},
            "cache": {"container_name": "cache"},
            "plain": {"image": "x"},
        }
    }
    override = {
        "services": {
            "extra": {"profiles": ["off"]},
            "cache": {"container_name": "my-cache"},
        }
    }
    assert fixed_container_names(compose, override) == {
        "web": "web",
        "my-cache": "cache",
    }
    # the choices of the install dialog win
    assert set(
        fixed_container_names(compose, override, {"tools": True, "web": False})
    ) == {"tools", "my-cache"}


async def test__failed_install_leaves_nothing_behind(manager, tmp_path, monkeypatch):
    docker = manager.client
    action = docker.async_container_action

    async def start_fails(id, name):
        if name == "start":
            raise DockerError(500, "port is already allocated")

        await action(id, name)

    monkeypatch.setattr(docker, "async_container_action", start_fails)
    data = await docker.async_fetch()
    app = store_app("1.10.0", 3)
    app.files = {"config.yaml": "default"}
    with pytest.raises(AppError, match="already allocated"):
        await manager.async_install_store_app(app, data=data)

    assert not docker.containers
    assert not (tmp_path / "apps" / "whoami").exists()
    assert not (tmp_path / "data" / "whoami").exists()
    assert "whoami" not in manager.settings


def secret(tmp_path) -> str:
    env = (tmp_path / "apps" / "whoami" / ".env").read_text(encoding="utf-8")
    return next(line for line in env.splitlines() if line.startswith("SECRET="))


async def test__app_removed_outside_is_installed_again_with_its_secrets(
    manager, tmp_path
):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        store_app("1.10.0", 3), values={"APP_PORT": "8123"}, data=data
    )
    before = secret(tmp_path)
    manager.client.containers.clear()  # pruned while stopped
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(store_app("1.10.0", 3), data)
    assert ports["reinstall"] and not ports["name_error"]
    assert ports["web_port"] == 8123  # the port chosen before

    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    assert manager.client.containers
    assert secret(tmp_path) == before
    assert manager.get("whoami").store["web_port"] == "8123"


async def removed_outside_with_history(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    new = store_app("1.11.0", 4)
    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
    await manager.async_update(data.apps["whoami"], update, data)
    manager.client.containers.clear()
    assert manager.history_versions("whoami") == ["1.10.0"]
    return await manager.client.async_fetch()


async def test__failed_reinstall_keeps_the_settings_of_the_app(manager):
    data = await removed_outside_with_history(manager)
    manager.client.add_container(
        "other", "nginx", ports=[{"PrivatePort": 80, "PublicPort": 8099, "Type": "tcp"}]
    )
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match="8099"):
        await manager.async_install_store_app(store_app("1.11.0", 4), data=data)

    assert manager.history_versions("whoami") == ["1.10.0"]
    assert manager.get("whoami").store["version"] == "1.11.0"


async def test__reinstall_into_the_earlier_folder_keeps_the_history(manager):
    data = await removed_outside_with_history(manager)
    await manager.async_install_store_app(store_app("1.11.0", 4), data=data)
    assert manager.history_versions("whoami") == ["1.10.0"]


async def test__install_into_a_new_folder_drops_the_old_history(manager, tmp_path):
    data = await removed_outside_with_history(manager)
    remove_tree((tmp_path / "apps" / "whoami").as_posix())
    await manager.async_install_store_app(
        store_app("1.11.0", 4), data=data, use_existing_data=True
    )
    assert manager.history_versions("whoami") == []


async def test__reinstall_dialog_gets_the_earlier_answers_but_no_secrets(manager):
    fields = [
        *CONFIG["form_fields"],
        {"type": "text", "label": "User", "env_variable": "USER", "default": "admin"},
    ]
    app = parse_runtipi(
        json.dumps({**CONFIG, "form_fields": fields}), COMPOSE, None, "tipi"
    )
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(app, values={"USER": "me"}, data=data)
    manager.client.containers.clear()
    data = await manager.client.async_fetch()

    ports = await manager.async_check_ports(app, data)
    assert ports["values"] == {"USER": "me"}  # SECRET is generated: not sent


async def test__an_app_is_installed_once_from_any_repository(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    other = parse_runtipi(json.dumps(CONFIG), COMPOSE, None, "other")

    ports = await manager.async_check_ports(other, data, name="whoami-2")
    assert ports["name_error"] == "Whoami is already installed as whoami."
    for app, name in ((store_app("1.10.0", 3), "whoami-2"), (other, "whoami-2")):
        with pytest.raises(AppError, match="already installed as whoami"):
            await manager.async_install_store_app(app, name, data=data)


async def test__uninstall_works_when_the_files_were_deleted(manager, tmp_path):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    (tmp_path / "apps" / "whoami" / "compose.yaml").unlink()
    data = await manager.client.async_fetch()

    await manager.async_uninstall(data.apps["whoami"], data)
    assert not manager.client.containers


async def test__install_never_writes_a_folder_of_someone_else(manager, tmp_path):
    compose = tmp_path / "apps" / "whoami" / "compose.yaml"
    compose.parent.mkdir(parents=True)
    compose.write_text("mine")  # a project taken down with docker compose down
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(store_app("1.10.0", 3), data)
    assert "not installed from an app store" in ports["name_error"]

    message = "`.*/apps/whoami` has files that were not installed from an app store"
    with pytest.raises(AppError, match=message):
        await manager.async_install_store_app(store_app("1.10.0", 3), data=data)

    assert compose.read_text() == "mine"
    assert sorted(p.name for p in compose.parent.iterdir()) == ["compose.yaml"]


async def test__install_refuses_the_folder_of_the_app_from_another_store(
    manager, tmp_path
):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    manager.client.containers.clear()
    data = await manager.client.async_fetch()
    other = parse_runtipi(json.dumps(CONFIG), COMPOSE, None, "other")

    with pytest.raises(
        AppError, match="holds `Whoami` from another repository, `tipi`"
    ):
        await manager.async_install_store_app(other, data=data)

    config = {**CONFIG, "id": "echo", "name": "Echo"}
    another = parse_runtipi(json.dumps(config), COMPOSE, None, "tipi")
    with pytest.raises(AppError, match="holds another app, `Whoami`"):
        await manager.async_install_store_app(another, "whoami", data=data)

    # the same app under an id from before accents became plain letters
    manifest = tmp_path / "apps" / "whoami" / ".docker-apps" / "manifest.json"
    manifest.write_text(
        json.dumps({"repo_id": "tipi", "app_id": "wh-ami", "name": "Whoami"})
    )
    assert await manager.async_install_store_app(store_app("1.10.0", 3), data=data)


async def test__install_refuses_a_file_where_the_folder_goes(manager, tmp_path):
    (tmp_path / "apps").mkdir()
    (tmp_path / "apps" / "whoami").write_text("a file")
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(store_app("1.10.0", 3), data)
    assert "not installed from an app store" in ports["name_error"]


async def test__failed_reinstall_keeps_the_folder(manager, tmp_path, monkeypatch):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    manager.client.containers.clear()
    data = await manager.client.async_fetch()

    async def apply_fails(*args, **kwargs):
        raise DockerError(500, "no space left")

    monkeypatch.setattr(manager, "_async_apply", apply_fails)
    with pytest.raises(AppError, match="no space left"):
        await manager.async_install_store_app(store_app("1.10.0", 3), data=data)

    assert (tmp_path / "apps" / "whoami" / ".env").exists()


async def test__prune_volumes_keeps_volumes_of_installed_apps(manager, tmp_path):
    project = "com.docker.compose.project"
    (tmp_path / "apps" / "mine").mkdir(parents=True)
    (tmp_path / "apps" / "mine" / "compose.yaml").write_text("services: {}\n")
    manager.client.volumes = {
        name: {"Name": name, "Labels": labels, "UsageData": usage}
        for name, labels, usage in (
            ("orphan", {}, {"RefCount": 0, "Size": 100}),
            ("in-use", {}, {"RefCount": 1, "Size": 100}),
            # a project taken down: no containers, but its folder is there
            ("mine_db", {project: "mine"}, {"RefCount": 0, "Size": 100}),
            ("gone_db", {project: "gone"}, {"RefCount": 0, "Size": 50}),
            ("not-counted", {}, {"RefCount": -1, "Size": -1}),
        )
    }
    # a container that is no compose project (installed by hand) uses no project
    manager.client.add_container("homeassistant", "ghcr.io/home-assistant/x:1")
    data = await manager.client.async_fetch()

    result = await manager.async_prune_volumes(data)
    assert result == {"space_reclaimed": 150, "removed": 2}
    assert sorted(manager.client.volumes) == ["in-use", "mine_db", "not-counted"]


async def test__uninstall_with_data_removes_folders(manager, tmp_path):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    assert (tmp_path / "data" / "whoami").is_dir()  # made before the app starts
    data = await manager.client.async_fetch()

    await manager.async_uninstall(data.apps["whoami"], data, remove_data=True)

    assert not manager.client.containers
    assert not (tmp_path / "apps" / "whoami").exists()
    assert not (tmp_path / "data" / "whoami").exists()
    assert manager.get("whoami").store is None


async def test__install_refuses_a_data_folder_with_files_of_someone_else(
    manager, tmp_path
):
    mine = tmp_path / "data" / "whoami"
    mine.mkdir(parents=True)
    (mine / "photos.db").write_text("mine")
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(store_app("1.10.0", 3), data)
    assert ports["existing_data"].endswith("/data/whoami")  # the dialog asks
    assert ports["name_error"] is None

    with pytest.raises(AppError, match="already has files"):
        await manager.async_install_store_app(store_app("1.10.0", 3), data=data)

    assert (mine / "photos.db").read_text() == "mine"
    assert not (tmp_path / "apps" / "whoami").exists()

    # data moved from another server: the user says to use it
    await manager.async_install_store_app(
        store_app("1.10.0", 3), data=data, use_existing_data=True
    )
    assert (mine / "photos.db").read_text() == "mine"
    assert (tmp_path / "apps" / "whoami" / ".docker-apps" / "manifest.json").exists()


async def test__reinstall_uses_its_data_folder_again(manager, tmp_path):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    (tmp_path / "data" / "whoami" / "app.db").write_text("kept")
    manager.client.containers.clear()  # removed keeping its files
    data = await manager.client.async_fetch()

    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    assert (tmp_path / "data" / "whoami" / "app.db").read_text() == "kept"


@pytest.mark.parametrize(
    ("apps", "data_root", "name"), [("apps", "", "apps"), ("", "data", "data")]
)
async def test__install_refuses_a_name_that_is_a_root_folder(
    tmp_path, monkeypatch, apps, data_root, name
):
    monkeypatch.setattr(apps_module, "Store", MemoryStore)
    root = tmp_path.as_posix()
    manager = AppManager(
        fake_hass(),
        "entry",
        FakeDocker(),
        FakeRegistry(),
        f"{root}/{apps}".rstrip("/"),
        f"{root}/{data_root}".rstrip("/"),
    )
    await manager.async_setup()
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match="is or holds the"):
        await manager.async_install_store_app(store_app("1.10.0", 3), name, data=data)


async def test__uninstall_never_removes_a_root_folder(manager, tmp_path):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    # an install from before the check: its data folder holds the apps folder
    manager.apps_root = f"{tmp_path.as_posix()}/data/whoami/projects"
    (tmp_path / "data" / "whoami" / "projects").mkdir(parents=True)

    await manager.async_uninstall(data.apps["whoami"], data, remove_data=True)
    assert (tmp_path / "data" / "whoami" / "projects").exists()


async def test__uninstall_refuses_to_delete_unmounted_data(manager, tmp_path):
    from custom_components.docker_apps._paths import PathMap

    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    apps = tmp_path.as_posix() + "/apps"
    manager.paths = PathMap([(apps, apps)])  # the data folder isn't mounted

    with pytest.raises(AppError, match="not mounted"):
        await manager.async_uninstall(data.apps["whoami"], data, remove_data=True)

    assert manager.client.containers  # nothing was removed


async def test__launcher_is_on_for_store_apps_and_off_for_found_ones(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    assert manager.in_launcher("whoami")
    assert not manager.in_launcher("found-project")
    # a service (a broker) has no web UI to open
    assert not manager.in_launcher("whoami", has_web=False)

    await manager.async_configure("found-project", launcher=True)
    await manager.async_configure("whoami", launcher=False)
    assert manager.in_launcher("found-project")
    assert not manager.in_launcher("whoami")

    await manager.async_configure("found-project", launcher=None)
    assert "found-project" not in manager.settings  # back to defaults: nothing stored


async def test__check_ports_suggests_a_free_web_port(manager):
    manager.client.add_container(
        "other", "nginx", ports=[{"PrivatePort": 80, "PublicPort": 8099, "Type": "tcp"}]
    )
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(store_app("1.10.0", 3), data)
    assert ports["web_port_taken"] and ports["requested_web_port"] == 8099
    assert ports["web_port"] == 8100
    assert ports["busy"] == []

    ports = await manager.async_check_ports(store_app("1.10.0", 3), data, 9000)
    assert not ports["web_port_taken"] and ports["web_port"] == 9000


def test__host_ports_in_use_sees_listening_sockets():
    with socket.socket() as listener:
        listener.bind(("0.0.0.0", 0))
        listener.listen()
        taken = listener.getsockname()[1]
        assert host_ports_in_use({taken}) == {taken}

    assert host_ports_in_use({taken}) == set()


async def test__installing_is_known_while_the_install_runs(manager, monkeypatch):
    seen = {}
    apply = manager._async_apply

    async def watch(*args, **kwargs):
        seen.update(manager.installing)
        await apply(*args, **kwargs)

    monkeypatch.setattr(manager, "_async_apply", watch)
    app = store_app("1.10.0", 3)
    await manager.async_install_store_app(app, data=await manager.client.async_fetch())
    assert seen == {"whoami": app.id}
    assert manager.installing == {}


async def test__set_environment_keeps_the_change_in_the_override(manager, tmp_path):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    app = data.apps["whoami"]
    before = (tmp_path / "apps" / "whoami" / "compose.yaml").read_text(encoding="utf-8")

    await manager.async_set_environment(app, "whoami", {"PASSWORD": "pa$s"}, data)

    folder = tmp_path / "apps" / "whoami"
    assert (folder / "compose.yaml").read_text(encoding="utf-8") == before
    override = (folder / "compose.override.yaml").read_text(encoding="utf-8")
    assert override.startswith("# Your changes") and "PASSWORD: pa$$s" in override
    environment = await manager.async_environment(app)
    assert environment["services"]["whoami"]["PASSWORD"] == "pa$s"
    assert "SECRET" in environment["services"]["whoami"]  # the store's own stay
    assert environment["custom"]["whoami"] == ["PASSWORD"]
    container = next(iter(manager.client.containers.values()))
    assert "PASSWORD=pa$s" in container["Config"]["Env"]

    # a variable of the user is removed; one of the app gets its value back
    await manager.async_set_environment(app, "whoami", {"SECRET": "mine"}, data)
    environment = await manager.async_environment(app)
    original = environment["changed"]["whoami"]["SECRET"]  # to reset to
    assert original not in ("mine", None)
    await manager.async_set_environment(
        app, "whoami", {}, data, remove=["PASSWORD", "SECRET"]
    )
    environment = await manager.async_environment(app)
    assert "PASSWORD" not in environment["services"]["whoami"]
    assert environment["services"]["whoami"]["SECRET"] == original
    assert environment["custom"]["whoami"] == []
    assert environment["changed"]["whoami"] == {}


async def test__set_volumes_adds_and_removes_folders(manager, tmp_path):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    app = data.apps["whoami"]
    mounts = (await manager.async_volumes(app))["services"]["whoami"]
    assert [(m["target"], m["yours"]) for m in mounts] == [("/data", False)]

    # add a read-only folder: only the new one goes to the override
    wanted = [*mounts, {"source": "/srv/media", "target": "/media", "read_only": True}]
    await manager.async_set_volumes(app, "whoami", wanted, data)
    override = (tmp_path / "apps" / "whoami" / "compose.override.yaml").read_text(
        encoding="utf-8"
    )
    assert "- /srv/media:/media:ro" in override and "/data" not in override
    binds = next(iter(manager.client.containers.values()))["HostConfig"]["Binds"]
    assert "/srv/media:/media:ro" in binds and any(
        b.endswith(":/data:rw") for b in binds
    )
    mounts = (await manager.async_volumes(app))["services"]["whoami"]
    assert [(m["target"], m["yours"]) for m in mounts] == [
        ("/data", False),
        ("/media", True),
    ]

    # the app's own folder stays; a folder added by the user can go again
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match="come with the app"):
        await manager.async_set_volumes(app, "whoami", [mounts[1]], data)

    await manager.async_set_volumes(app, "whoami", [mounts[0]], data)
    override = (tmp_path / "apps" / "whoami" / "compose.override.yaml").read_text(
        encoding="utf-8"
    )
    assert "volumes" not in override
    binds = next(iter(manager.client.containers.values()))["HostConfig"]["Binds"]
    assert len(binds) == 1 and binds[0].endswith(":/data:rw")


async def test__set_volumes_uses_docker_volumes_and_refuses_system_paths(
    manager, tmp_path
):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    app = data.apps["whoami"]
    mounts = (await manager.async_volumes(app))["services"]["whoami"]

    manager.client.volumes["immich_model-cache"] = {"Name": "immich_model-cache"}
    with pytest.raises(AppError, match="can't be mounted"):
        await manager.async_set_volumes(
            app, "whoami", [*mounts, {"source": "/proc", "target": "/p"}], data
        )

    await manager.async_set_volumes(
        app,
        "whoami",
        [*mounts, {"source": "immich_model-cache", "target": "/cache"}],
        data,
    )
    override = (tmp_path / "apps" / "whoami" / "compose.override.yaml").read_text(
        encoding="utf-8"
    )
    assert "name: immich_model-cache" in override
    binds = next(iter(manager.client.containers.values()))["HostConfig"]["Binds"]
    assert "immich_model-cache:/cache:rw" in binds

    # a new volume is created, under the name given
    data = await manager.client.async_fetch()
    mounts = (await manager.async_volumes(data.apps["whoami"]))["services"]["whoami"]
    await manager.async_set_volumes(
        data.apps["whoami"],
        "whoami",
        [*mounts, {"source": "whoami_cache", "target": "/new"}],
        data,
    )
    assert "whoami_cache" in manager.client.volumes
    binds = next(iter(manager.client.containers.values()))["HostConfig"]["Binds"]
    assert "whoami_cache:/new:rw" in binds


async def test__volume_suggestions_are_grouped_and_cached(manager):
    manager.client.volumes["immich_model-cache"] = {
        "Name": "immich_model-cache",
        "Labels": {"com.docker.compose.project": "immich"},
    }
    manager.client.volumes["a" * 64] = {"Name": "a" * 64}
    cid = manager.client.add_container(
        "jellyfin", "jellyfin/jellyfin", project="jellyfin"
    )
    manager.client.containers[cid]["Mounts"] = [
        {"Type": "bind", "Source": "/srv/media", "Destination": "/media", "RW": True},
        {
            "Type": "bind",
            "Source": "/var/run/docker.sock",
            "Destination": "/var/run/docker.sock",
        },
    ]
    data = await manager.client.async_fetch()
    calls = 0
    volumes = manager.client.async_volumes

    async def counted():
        nonlocal calls
        calls += 1
        return await volumes()

    manager.client.async_volumes = counted
    first = await manager.async_volume_suggestions(data)
    await manager.async_volume_suggestions(data)
    assert calls == 1  # cached
    assert first["volumes"] == [{"source": "immich_model-cache", "app": "immich"}]
    assert first["apps"] == {"jellyfin": [{"source": "/srv/media", "target": "/media"}]}


def app_with(extra: str, version: str = "1.10.0", tipi: int = 3):
    """The whoami store app with more in its service."""
    config = {**CONFIG, "version": version, "tipi_version": tipi}
    compose = COMPOSE.replace("v1.10.0", f"v{version}") + extra
    return parse_runtipi(json.dumps(config), compose, None, "tipi")


DOCKER_SOCK = "      - /var/run/docker.sock:/var/run/docker.sock\n"


async def test__install_asks_before_giving_access_to_the_host(manager):
    app = app_with(DOCKER_SOCK + "    privileged: true\n")
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(app, data)
    assert ports["access"] == [
        "Full control of Docker (/var/run/docker.sock)",
        "Privileged mode (all devices, can leave the container)",
    ]
    with pytest.raises(HostAccessError, match="asks for access to the host"):
        await manager.async_install_store_app(app, data=data)

    assert not manager.client.containers

    await manager.async_install_store_app(app, data=data, allow_host_access=True)
    assert manager.get("whoami").store["access"] == ports["access"]


async def test__update_with_new_access_is_held_until_allowed(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    assert manager.get("whoami").store["access"] == []
    data = await manager.client.async_fetch()
    new = app_with(DOCKER_SOCK, "1.11.0", 4)

    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
    assert update.new_access == ["Full control of Docker (/var/run/docker.sock)"]
    assert "needs new access" in update.blocked
    with pytest.raises(HostAccessError, match="needs new access"):
        await manager.async_update(data.apps["whoami"], update, data)

    await manager.async_allow_access("whoami", new)
    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
    assert not update.blocked and update.has_update
    await manager.async_update(data.apps["whoami"], update, data)
    assert manager.get("whoami").store["version"] == "1.11.0"


async def test__update_with_the_same_access_goes_ahead(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        app_with(DOCKER_SOCK), data=data, allow_host_access=True
    )
    data = await manager.client.async_fetch()
    new = app_with(DOCKER_SOCK, "1.11.0", 4)
    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
    assert not update.blocked and not update.new_access


async def test__installed_before_access_was_asked_counts_its_files(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        app_with(DOCKER_SOCK), data=data, allow_host_access=True
    )
    del manager.get("whoami").store["access"]  # as stored by an older version
    data = await manager.client.async_fetch()
    new = app_with(DOCKER_SOCK + "    network_mode: host\n", "1.11.0", 4)
    update = (await manager.async_check_updates(data, {new.id: new}))["whoami"]
    assert update.new_access == ["Host network"]


@pytest.mark.parametrize(
    "extra",
    ["    env_file: ../immich/.env\n", "    extends: {file: /etc/compose.yaml}\n"],
)
async def test__store_app_never_reads_files_outside_its_folder(manager, extra):
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match="outside the app folder"):
        await manager.async_install_store_app(
            app_with(extra), data=data, allow_host_access=True
        )


async def test__data_files_with_a_generated_password_are_private(manager, monkeypatch):
    calls = []
    real = apps_module.write_text
    monkeypatch.setattr(
        apps_module,
        "write_text",
        lambda path, text, private=False, owner=None: (
            calls.append((path.replace("\\", "/").rsplit("/", 1)[-1], private, owner))
            or real(path, text, private, owner)
        ),
    )
    manager.owner = (1000, 1000)
    app = store_app("1.10.0", 3)
    app.files = {"users.yml.template": "secret: {{SECRET}}", "config.yaml": "plain"}
    await manager.async_install_store_app(app, data=await manager.client.async_fetch())
    assert ("users.yml", True, (1000, 1000)) in calls
    assert ("config.yaml", False, None) in calls


async def test__data_files_with_a_typed_password_are_private(manager, monkeypatch):
    calls = []
    real = apps_module.write_text
    monkeypatch.setattr(
        apps_module,
        "write_text",
        lambda path, text, private=False, owner=None: (
            calls.append((path.replace("\\", "/").rsplit("/", 1)[-1], private))
            or real(path, text, private, owner)
        ),
    )
    fields = [
        *CONFIG["form_fields"],
        {"type": "password", "label": "Admin", "env_variable": "ADMIN_PASSWORD"},
    ]
    app = parse_runtipi(
        json.dumps({**CONFIG, "form_fields": fields}), COMPOSE, None, "tipi"
    )
    app.files = {"admin.yml.template": "password: {{ADMIN_PASSWORD}}"}
    await manager.async_install_store_app(
        app,
        values={"ADMIN_PASSWORD": "typed-by-me"},
        data=await manager.client.async_fetch(),
    )
    assert ("admin.yml", True) in calls


async def test__install_is_refused_when_the_app_asks_more_than_shown(manager):
    app = app_with(DOCKER_SOCK + "    privileged: true\n")
    data = await manager.client.async_fetch()
    shown = ["Full control of Docker (/var/run/docker.sock)"]
    # the store changed while the dialog was open: privileged was not shown
    with pytest.raises(HostAccessError, match="Privileged mode"):
        await manager.async_install_store_app(
            app, data=data, allow_host_access=True, allowed_access=shown
        )

    assert not manager.client.containers
    await manager.async_install_store_app(
        app,
        data=data,
        allow_host_access=True,
        allowed_access=[
            *shown,
            "Privileged mode (all devices, can leave the container)",
        ],
    )


async def test__allowing_an_update_is_refused_when_it_asks_more_than_shown(manager):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    new = app_with(DOCKER_SOCK + "    network_mode: host\n", "1.11.0", 4)
    with pytest.raises(HostAccessError, match="Host network"):
        await manager.async_allow_access(
            "whoami", new, ["Full control of Docker (/var/run/docker.sock)"]
        )

    assert manager.get("whoami").store["access"] == []


@pytest.mark.parametrize(
    ("values", "error"),
    [
        ({"SECRET": "pw\nAPP_DATA_DIR=/"}, "SECRET can't contain a line break"),
        ({"SECRET": "pw\rX=1"}, "line break"),
        ({"X\nAPP_DATA_DIR": "/"}, "is not a variable name"),
    ],
)
async def test__values_that_would_add_lines_to_env_are_refused(
    manager, tmp_path, values, error
):
    data = await manager.client.async_fetch()
    with pytest.raises(AppError, match=error):
        await manager.async_install_store_app(
            store_app("1.10.0", 3), values=values, data=data
        )

    assert not (tmp_path / "apps" / "whoami").exists()
    assert not manager.client.containers


async def test__update_check_renders_store_apps_off_the_loop(manager, monkeypatch):
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(store_app("1.10.0", 3), data=data)
    data = await manager.client.async_fetch()
    jobs = []
    run = manager.hass.async_add_executor_job

    async def record(func, *args):
        jobs.append(getattr(func, "__name__", ""))
        return await run(func, *args)

    monkeypatch.setattr(manager.hass, "async_add_executor_job", record)
    render = manager._render
    on_loop = []

    def watched_render(*args, **kwargs):
        # in a job: the access check, or the list of changed services
        on_loop.append(jobs[-1:] not in (["new_access"], ["images"]))
        return render(*args, **kwargs)

    monkeypatch.setattr(manager, "_render", watched_render)
    new = store_app("1.11.0", 4)
    await manager.async_check_updates(data, {new.id: new})
    assert {"new_access", "images"} <= set(jobs)
    assert on_loop == [False, False]


async def test__install_and_its_dialog_render_off_the_loop(manager, monkeypatch):
    data = await manager.client.async_fetch()
    run = manager.hass.async_add_executor_job
    in_job = []

    async def record(func, *args):
        in_job.append(True)
        try:
            return await run(func, *args)
        finally:
            in_job.pop()

    monkeypatch.setattr(manager.hass, "async_add_executor_job", record)
    render = manager._render
    on_loop = []

    def watched_render(*args, **kwargs):
        on_loop.append(not in_job)
        return render(*args, **kwargs)

    monkeypatch.setattr(manager, "_render", watched_render)
    app = store_app("1.10.0", 3)
    ports = await manager.async_check_ports(app, data)
    assert ports["web_port"] and ports["access"] == []
    await manager.async_install_store_app(app, data=data)
    assert on_loop == [False, False]


async def test__a_moved_repository_keeps_its_installed_apps(manager, tmp_path):
    data = await manager.client.async_fetch()
    app = store_app("1.10.0", 3)
    key = await manager.async_install_store_app(app, data=data)
    manager.settings[key].history.append({"store": {"repo_id": "tipi"}})
    manager.settings["other"] = apps_module.AppSettings(store={"repo_id": "else"})

    assert await manager.async_move_repository("tipi", "new-tipi") == [key]

    assert manager.settings[key].store["repo_id"] == "new-tipi"
    assert manager.settings[key].history[0]["store"]["repo_id"] == "new-tipi"
    assert manager.settings["other"].store["repo_id"] == "else"
    manifest = json.loads(
        (tmp_path / "apps" / key / ".docker-apps" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["repo_id"] == "new-tipi"
    assert manifest["id"] == f"new-tipi.{manifest['app_id']}"
    # its updates come from the new address: the app is the store app there
    moved = parse_runtipi(json.dumps(CONFIG), COMPOSE, None, "new-tipi")
    assert manager.installed_as(moved, await manager.client.async_fetch()) == key
    assert await manager.async_move_repository("tipi", "new-tipi") == []
