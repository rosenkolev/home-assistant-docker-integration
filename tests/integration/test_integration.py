import asyncio
import copy
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.docker_apps import (
    DOMAIN,
    async_remove_config_entry_device,
    async_update_app_devices,
    config_flow,
    entity,
    websocket,
)
from custom_components.docker_apps._docker_client import DockerError
from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps.apps import AppSettings
from custom_components.docker_apps.catalog import CatalogError
from custom_components.docker_apps.diagnostics import (
    async_get_config_entry_diagnostics,
)
from tests.unit.test_variants import PHOTOS


def entity_ids(hass, entry, domain: str) -> list[str]:
    return [
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == domain
    ]


async def call(hass, name: str, response: bool = False, **data):
    return await hass.services.async_call(
        DOMAIN, name, data, blocking=True, return_response=response
    )


async def test__setup_should_add_host_and_app_entities(hass, entry):
    assert entry.state is ConfigEntryState.LOADED
    states = {s.entity_id: s for s in hass.states.async_all()}
    for domain in ("sensor", "switch", "button"):
        assert entity_ids(hass, entry, domain), domain

    status = next(
        states[i] for i in entity_ids(hass, entry, "sensor") if "immich_status" in i
    )
    assert status.state == "running"
    assert status.attributes["docker_app"] == "immich"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test__managed_app_should_update(hass, entry):
    await call(hass, "manage", app="immich", managed=True)
    (update_id,) = entity_ids(hass, entry, "update")
    state = hass.states.get(update_id)
    assert state.state == "on"
    assert state.attributes["latest_version"] == "v2.2.0"

    await hass.services.async_call(
        "update", "install", {"entity_id": update_id}, blocking=True
    )
    await call(hass, "check_updates")
    assert hass.states.get(update_id).attributes["installed_version"] == "v2.2.0"


async def test__rollback_also_to_the_version_shown_as_installed(hass, entry):
    await call(hass, "manage", app="immich", managed=True)
    (update_id,) = entity_ids(hass, entry, "update")
    before = copy.deepcopy(entry.runtime_data.updates.data["immich"])
    await hass.services.async_call(
        "update", "install", {"entity_id": update_id}, blocking=True
    )
    # as after an update that failed but was kept: the check still shows the
    # version before it, the backup of which is there to go back to
    entry.runtime_data.updates.data["immich"] = before
    assert before.installed_version == "v2.1.0" and before.has_update
    await hass.services.async_call(
        "update",
        "install",
        {"entity_id": update_id, "version": "v2.1.0"},
        blocking=True,
    )
    await call(hass, "check_updates")
    assert hass.states.get(update_id).attributes["installed_version"] == "v2.1.0"


async def test__only_admins_update_start_or_stop_apps(hass, entry, monkeypatch):
    await call(hass, "manage", app="immich", managed=True)
    (update_id,) = entity_ids(hass, entry, "update")
    (switch_id,) = entity_ids(hass, entry, "switch")
    button_ids = entity_ids(hass, entry, "button")
    # HA lets every user control every entity
    control = SimpleNamespace(check_entity=lambda entity_id, policy: True)
    users = {
        "guest": SimpleNamespace(id="guest", is_admin=False, permissions=control),
        "owner": SimpleNamespace(id="owner", is_admin=True, permissions=control),
    }

    async def get_user(user_id):
        return users.get(user_id)

    monkeypatch.setattr(
        hass, "auth", SimpleNamespace(async_get_user=get_user), raising=False
    )
    guest, owner = users["guest"], users["owner"]
    user = Context(user_id=guest.id)
    # HA itself refuses update actions of non-admins (Unauthorized)
    for service in ("install", "skip"):
        with pytest.raises(HomeAssistantError, match="Unauthorized"):
            await hass.services.async_call(
                "update", service, {"entity_id": update_id}, blocking=True, context=user
            )

    assert hass.states.get(update_id).attributes["installed_version"] == "v2.1.0"
    # every user can control entities: the app refuses non-admins itself
    for domain, service, entity_id in [
        ("switch", "turn_off", switch_id),
        *(("button", "press", b) for b in button_ids),
    ]:
        with pytest.raises(HomeAssistantError, match="Unauthorized"):
            await hass.services.async_call(
                domain, service, {"entity_id": entity_id}, blocking=True, context=user
            )

    assert hass.states.get(switch_id).state == "on"

    admin = Context(user_id=owner.id)
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True, context=admin
    )
    assert hass.states.get(switch_id).state == "off"
    await hass.services.async_call(
        "update", "install", {"entity_id": update_id}, blocking=True, context=admin
    )
    await call(hass, "check_updates")
    assert hass.states.get(update_id).attributes["installed_version"] == "v2.2.0"


async def test__app_entities_should_control_the_app(hass, entry):
    (switch_id,) = entity_ids(hass, entry, "switch")
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    assert hass.states.get(switch_id).state == "off"
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch_id}, blocking=True
    )
    for button_id in entity_ids(hass, entry, "button"):
        await hass.services.async_call(
            "button", "press", {"entity_id": button_id}, blocking=True
        )

    assert hass.states.get(switch_id).state == "on"


async def test__services(hass, entry):
    logs = await call(hass, "logs", response=True, app="immich")
    assert logs["logs"]
    await call(hass, "recreate", app="immich")
    await call(hass, "container_restart", container="immich_server")
    for kind in ("containers", "containers_apps", "images", "volumes"):
        assert "removed" in await call(hass, "prune", response=True, kind=kind)

    # several kinds in one call: one total
    result = await call(hass, "prune", response=True, kind=["containers", "networks"])
    assert set(result) == {"removed", "space_reclaimed"}
    assert entry.runtime_data.pruning == 0


async def test__prune_removes_volumes_before_containers(hass, entry, docker):
    runtime = entry.runtime_data
    pruned = []
    prune_volumes = runtime.manager.async_prune_volumes

    async def volumes(data):
        pruned.append("volumes")
        return await prune_volumes(data)

    async def others(kind, filters=None):
        pruned.append(kind)
        return {"SpaceReclaimed": 0}

    runtime.manager.async_prune_volumes = volumes
    docker.async_prune = others
    await call(hass, "prune", response=True, kind=["containers", "volumes"])
    # the volumes of stopped containers removed in the same clean-up stay
    assert pruned == ["volumes", "containers"]


async def test__prune_that_fails_later_raises_unless_the_result_is_read(
    hass, entry, docker
):
    async def fail(kind, filters=None):
        raise DockerError(500, "a prune operation is already running")

    docker.async_prune = fail
    # the volumes are removed first, then the containers fail
    with pytest.raises(HomeAssistantError, match="already running"):
        await call(hass, "prune", kind=["volumes", "containers"])

    result = await call(hass, "prune", response=True, kind=["volumes", "containers"])
    assert "already running" in result["error"]
    assert entry.runtime_data.pruning == 0


async def test__resources_answer_at_once_while_a_clean_up_runs(hass, entry):
    runtime = entry.runtime_data
    connection = MagicMock()

    async def resources() -> dict:
        running = set(hass._background_tasks)
        websocket.ws_resources(hass, connection, {"id": 1})
        await asyncio.gather(*(hass._background_tasks - running))
        return connection.send_result.call_args[0][1]

    shown = await resources()
    assert shown["pruning"] is False
    runtime.pruning = 1
    # Docker would block the lists now: the last ones come back, marked
    runtime.client.async_images = None
    during = await resources()
    assert during["pruning"] is True
    assert during["images"] == shown["images"]
    runtime.pruning = 0


async def test__websocket_commands(hass, entry):
    connection = MagicMock()
    for handler, msg in (
        (websocket.ws_state, {}),
        (websocket.ws_store, {}),
        (websocket.ws_resources, {}),
        (websocket.ws_app_environment, {"app": "immich"}),
        (websocket.ws_app_volumes, {"app": "immich"}),
    ):
        # async commands answer from a background task
        running = set(hass._background_tasks)
        handler(hass, connection, {"id": 1, **msg})
        await asyncio.gather(*(hass._background_tasks - running))

    assert connection.send_result.call_count == 5
    connection.send_error.assert_not_called()


async def test__about_shows_what_the_install_dialog_shows(hass, entry):
    connection = MagicMock()
    running = set(hass._background_tasks)
    websocket.ws_app_about(hass, connection, {"id": 1, "app": "immich"})
    await asyncio.gather(*(hass._background_tasks - running))
    connection.send_error.assert_not_called()
    about = connection.send_result.call_args[0][1]
    assert {s["name"] for s in about["services"]} >= {"database", "redis"}
    for key in ("requires", "entities", "mqtt", "ports", "access"):
        assert key in about


async def test__state_should_tell_why_a_container_failed(hass, entry, docker):
    server = next(c for c in docker.containers.values() if "server" in c["Names"][0])
    server.update(State="exited", ExitCode=1)
    docker.logs = "starting\nError: database is not reachable\nhttps://docs\n\n"
    coordinator = entry.runtime_data.docker
    coordinator._details.clear()  # as the die event does
    await coordinator.async_refresh()
    connection = MagicMock()
    running = set(hass._background_tasks)
    websocket.ws_state(hass, connection, {"id": 1})
    await asyncio.gather(*(hass._background_tasks - running))
    apps = connection.send_result.call_args[0][1]["apps"]
    (failed,) = (
        c for a in apps for c in a["containers"] if c["name"] == "immich_server"
    )
    assert failed["exit_code"] == 1
    assert failed["finished"].startswith("2026-10-23T11:00")
    assert failed["reason"] == "Error: database is not reachable"

    # docker stop (143) is no failure: no log is read, no reason shown; the
    # cache sees the new state in the list without an event
    server.update(State="running")
    await coordinator.async_refresh()
    server.update(State="exited", ExitCode=143)
    docker.logs = "should not be read\n"
    await coordinator.async_refresh()
    stopped = next(
        c for c in coordinator.data.containers.values() if c.name == "immich_server"
    )
    assert stopped.exit_code == 143 and stopped.last_log is None


async def test__a_docker_event_while_a_log_is_read_doesnt_fail_the_refresh(
    hass, entry, docker
):
    server = next(c for c in docker.containers.values() if "server" in c["Names"][0])
    server.update(State="exited", ExitCode=1)
    coordinator = entry.runtime_data.docker

    async def logs(id, tail=100, since=None, timestamps=False, tty=False):
        # a restart policy starts it again while its log is read
        coordinator._handle_event(
            {"Action": "start", "Actor": {"ID": id, "Attributes": {"name": "x"}}}
        )
        return "Error: database is not reachable\n"

    docker.async_container_logs = logs
    coordinator._details.clear()  # as the die event does
    await coordinator.async_refresh()
    assert coordinator.last_update_success


async def test__diagnostics(hass, entry):
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics


async def test__config_flow_should_suggest_folders(hass, docker):
    flow = hass.config_entries.flow
    with patch.object(config_flow, "DockerClient", lambda url: docker):
        result = await flow.async_init(DOMAIN, context={"source": "user"})
        result = await flow.async_configure(
            result["flow_id"], {"docker_url": "unix:///var/run/docker.sock"}
        )

    assert result["step_id"] == "folders"
    assert result["data_schema"]({})["apps_root"].endswith("/apps")


async def test__options_flow(hass, entry):
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"],
        {
            "untracked_images": "redis, postgres",
            "apps_root": entry.data["apps_root"],
            "data_root": entry.data["data_root"],
            "read_only": True,
            "update_hours": 12,
        },
    )
    assert entry.options["untracked_images"] == ["redis", "postgres"]


async def test__services_of_a_store_app_are_not_skipped_alone(hass, entry):
    await call(hass, "manage", app="immich", managed=True)
    # as if installed from a store: its services change with the package
    entry.runtime_data.updates.data["immich"].store_app = SimpleNamespace()
    with pytest.raises(ServiceValidationError, match="one package"):
        await call(hass, "skip_update", app="immich", services=["redis"])


async def test__more_services(hass, entry):
    await call(hass, "manage", app="immich", managed=True)
    await call(hass, "skip_update", app="immich", services=["redis"])
    updated = await call(
        hass, "update_services", response=True, app="immich", services=["redis"]
    )
    assert updated == {"updated": {"redis": "8.1"}}
    await call(hass, "check_updates", repositories=True)
    await call(hass, "container_stop", container="immich_server")
    for name, data in (
        ("recreate", {"app": "missing"}),
        ("container_start", {"container": "missing"}),
        ("logs", {}),
        ("install", {"store_app": "missing"}),
    ):
        with pytest.raises(ServiceValidationError):
            await call(hass, name, response=name in ("logs", "install"), **data)

    await call(hass, "uninstall", app="immich")
    assert "immich" not in entry.runtime_data.docker.data.apps


async def test__websocket_errors_and_logs(hass, entry):
    connection = MagicMock(subscriptions={})
    for handler, msg in (
        (websocket.ws_store_app, {"app_id": "missing"}),
        (websocket.ws_store_ports, {"app_id": "missing"}),
        (websocket.ws_app_environment, {"app": "missing"}),
        (websocket.ws_app_volumes, {"app": "missing"}),
    ):
        running = set(hass._background_tasks)
        handler(hass, connection, {"id": 1, **msg})
        await asyncio.gather(*(hass._background_tasks - running))

    assert connection.send_error.call_count == 4

    running = set(hass._background_tasks)
    websocket.ws_logs_subscribe(
        hass, connection, {"id": 2, "container": "immich_server", "tail": 10}
    )
    await asyncio.gather(*(hass._background_tasks - running))
    sent = [c.args[0]["event"] for c in connection.send_message.call_args_list]
    assert sent[-1] == {"end": True}


async def test__docker_events_should_refresh_and_fire(hass, entry, docker):
    fired = []
    hass.bus.async_listen("docker_apps_event", fired.append)
    container = next(iter(docker.containers.values()))
    docker.events.put_nowait(
        {
            "Action": "die",
            "Actor": {"ID": container["Id"], "Attributes": container["Labels"]},
        }
    )
    docker.events.put_nowait({"Action": "exec_start: sh"})
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    assert [e.data["action"] for e in fired] == ["die"]


async def test__events_in_a_row_should_show_the_last_state_soon(hass, entry, docker):
    coordinator = entry.runtime_data.docker
    key, container = next(iter(coordinator.data.containers.items()))
    event = {"Action": "die", "Actor": {"ID": container.id, "Attributes": {}}}
    # the second event comes right after the refresh for the first one
    coordinator._handle_event(event)
    await hass.async_block_till_done()
    await docker.async_container_action(container.id, "stop")
    coordinator._handle_event(event)
    await asyncio.sleep(1.5)
    await hass.async_block_till_done()
    assert coordinator.data.containers[key].state == "exited"


async def test__repository_flow_should_check_the_repository(hass, entry):
    flows = hass.config_entries.subentries
    result = await flows.async_init(
        (entry.entry_id, "repository"), context={"source": "user"}
    )
    result = await flows.async_configure(
        result["flow_id"], {"url": "https://example.com/apps"}
    )
    assert result["errors"] == {"kind": "unknown_kind"}
    with (
        patch.object(
            config_flow, "async_fetch_repository", side_effect=CatalogError("down")
        ),
        patch.object(config_flow, "async_get_clientsession"),
    ):
        result = await flows.async_configure(
            result["flow_id"],
            {"url": "https://example.com/apps", "kind": "casaos"},
        )

    assert result["errors"] == {"base": "cannot_fetch"}


async def test__repository_refresh_should_download_again_and_count_the_apps(
    hass, entry
):
    url = "https://example.com/apps"
    runtime = entry.runtime_data
    refreshed = []

    async def refresh():
        refreshed.append(url)
        runtime.catalog.apps = {
            f"{repo_id}.{name}": SimpleNamespace(repo_id=repo_id)
            for name in ("a", "b", "c")
        }

    repo_id = config_flow.repo_id_for(url)
    runtime.catalog.async_refresh = refresh
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data=MappingProxyType({"url": url, "kind": "casaos", "name": "apps"}),
            subentry_type="repository",
            title="apps (1 apps)",
            unique_id=url,
        ),
    )
    await hass.async_block_till_done()
    subentry_id = next(iter(entry.subentries))
    flows = hass.config_entries.subentries

    async def submit():
        result = await flows.async_init(
            (entry.entry_id, "repository"),
            context={"source": "reconfigure", "subentry_id": subentry_id},
        )
        assert result["step_id"] == "reconfigure"
        return await flows.async_configure(result["flow_id"], {})

    result = await submit()
    assert result["reason"] == "reconfigure_successful"
    assert refreshed
    assert entry.subentries[subentry_id].title == "apps (3 apps)"

    async def empty():
        runtime.catalog.apps = {}

    runtime.catalog.async_refresh = empty
    assert (await submit())["errors"] == {"base": "no_apps"}

    async def fail():
        runtime.catalog.errors[repo_id] = "down"

    runtime.catalog.async_refresh = fail
    assert (await submit())["errors"] == {"base": "cannot_fetch"}

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert (await submit())["reason"] == "not_loaded"


async def test__repository_at_a_new_url_keeps_the_apps_installed_from_it(
    hass, entry, monkeypatch
):
    old = "https://github.com/me/app-store"
    new = "https://github.com/me/docker-apps-store"
    old_id, new_id = config_flow.repo_id_for(old), config_flow.repo_id_for(new)
    runtime = entry.runtime_data
    monkeypatch.setattr(runtime.updates, "async_check_now", AsyncMock())
    runtime.manager.settings["web"] = AppSettings(
        managed=True,
        store={"repo_id": old_id, "app_id": "web", "name": "Web"},
        history=[{"dir": "/x", "store": {"repo_id": old_id, "app_id": "web"}}],
    )
    for url in (old, "https://example.com/other"):
        hass.config_entries.async_add_subentry(
            entry,
            ConfigSubentry(
                data=MappingProxyType(
                    {"url": url, "kind": "docker_apps", "name": "app-store"}
                ),
                subentry_type="repository",
                title="app-store (1 apps)",
                unique_id=url,
            ),
        )

    await hass.async_block_till_done()
    subentry_id = next(k for k, s in entry.subentries.items() if s.data["url"] == old)
    flows = hass.config_entries.subentries

    async def submit(url):
        result = await flows.async_init(
            (entry.entry_id, "repository"),
            context={"source": "reconfigure", "subentry_id": subentry_id},
        )
        return await flows.async_configure(result["flow_id"], {"url": url})

    assert (await submit("https://example.com/other"))["reason"] == (
        "already_configured"
    )
    with (
        patch.object(
            config_flow, "async_fetch_repository", side_effect=CatalogError("gone")
        ),
        patch.object(config_flow, "async_get_clientsession"),
    ):
        assert (await submit(new))["errors"] == {"base": "cannot_fetch"}

    assert runtime.manager.settings["web"].store["repo_id"] == old_id

    with (
        patch.object(
            config_flow,
            "async_fetch_repository",
            AsyncMock(return_value=([object(), object()], None, None)),
        ),
        patch.object(config_flow, "async_get_clientsession"),
    ):
        result = await submit(new + "/")

    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    subentry = entry.subentries[subentry_id]
    assert subentry.data["url"] == new
    assert subentry.unique_id == new
    assert subentry.title == "me/docker-apps-store (2 apps)"
    assert subentry.data["name"] == "me/docker-apps-store"
    settings = runtime.manager.settings["web"]
    assert settings.store["repo_id"] == new_id
    assert settings.history[0]["store"]["repo_id"] == new_id
    assert new_id in runtime.catalog.repositories
    assert old_id not in runtime.catalog.repositories


ENTITIES = """
x-docker-apps:
  http:
    poll: /api/state
    port: 8780
  entities:
    phone:
      platform: sensor
      name: Connected phone
      value: phone
    pairing:
      platform: binary_sensor
      value: pairing_secs_left
    pair:
      platform: button
      name: Pair new phone
      press: { path: /api/pair }
    volume:
      platform: number
      value: volume
      set: { path: /api/volume, body: { volume: "{value}" } }
    jack:
      platform: switch
      value: jack
      turn_on: { path: /api/jack, body: { "on": true } }
      turn_off: { path: /api/jack, body: { "on": false } }
    temperature:
      platform: sensor
      value: temp
      device_class: temperature
      unit: kg
"""


async def test__declared_entities_follow_the_compose_file(hass, entry, tmp_path):
    runtime = entry.runtime_data
    calls = []
    state = {"phone": "Pixel", "pairing_secs_left": 30, "volume": 40, "jack": True}

    async def request(self, command, value=None):
        calls.append((command.method, command.path, value))
        return state if command.method == "GET" else None

    compose = tmp_path / "apps" / "immich" / "compose.yaml"
    original = compose.read_text(encoding="utf-8")

    async def write(text):
        compose.write_text(text, encoding="utf-8", newline="\n")
        await settle()

    async def settle():
        # a refresh of a Docker event may run as a background task, which
        # async_block_till_done doesn't wait for: read after it, then sync
        await runtime.manager.async_refresh_definitions(runtime.docker.data)
        async with runtime.manager._definitions_lock:
            pass

        runtime.app_entities.async_sync()
        await hass.async_block_till_done()

    registry = er.async_get(hass)

    def declared() -> dict[str, str]:
        return {
            e.unique_id.rsplit("_def_", 1)[1]: e.entity_id
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
            if "_def_" in e.unique_id
        }

    with patch(
        "custom_components.docker_apps.app_entities.AppHttp.async_request", request
    ):
        await write(original + ENTITIES)
        ids = declared()
        # the sensor with a unit that doesn't fit its class is left out alone
        assert set(ids) == {"phone", "pairing", "pair", "volume", "jack"}
        assert hass.states.get(ids["phone"]).state == "Pixel"
        assert hass.states.get(ids["pairing"]).state == "on"
        assert hass.states.get(ids["volume"]).state == "40.0"
        assert hass.states.get(ids["jack"]).state == "on"

        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": ids["volume"], "value": 55},
            blocking=True,
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": ids["pair"]}, blocking=True
        )
        assert ("POST", "/api/volume", 55) in calls
        assert ("POST", "/api/pair", None) in calls

        # a declaration that goes, goes from the entity registry too
        await write(original)
        assert declared() == {}


async def test__only_removed_app_devices_can_be_deleted(hass, entry):
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert not any(
        [await async_remove_config_entry_device(hass, entry, d) for d in devices]
    )


async def test__mqtt_devices_of_an_app_are_connected_via_its_device(hass, entry):
    from custom_components.docker_apps._definition import AppDefinition
    from custom_components.docker_apps.entity import app_web

    runtime = entry.runtime_data
    port = app_web(runtime, runtime.docker.data.apps["immich"])[0]
    mqtt = ConfigEntry(
        domain="mqtt",
        title="MQTT",
        data={},
        options={},
        source="user",
        version=1,
        minor_version=1,
        unique_id=None,
        discovery_keys=MappingProxyType({}),
        subentries_data=None,
    )
    hass.config_entries._entries[mqtt.entry_id] = mqtt
    devices = dr.async_get(hass)

    def mqtt_device(name, url=None, via_device_id=None):
        return devices.async_get_or_create(
            config_entry_id=mqtt.entry_id,
            identifiers={("mqtt", name)},
            name=name,
            configuration_url=url,
            via_device_id=via_device_id,
        )

    other = mqtt_device("other", "http://192.168.0.2:1/")
    gateway = mqtt_device("gateway", f"http://192.168.0.96:{port}/#cec0")
    tv = mqtt_device("tv", via_device_id=gateway.id)
    er.async_get(hass).async_get_or_create(
        "button", "mqtt", "tv_power", device_id=tv.id, config_entry=mqtt
    )
    app = devices.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_immich"), entry.entry_id
    )

    # an app without MQTT gets no devices
    async_update_app_devices(hass, entry)
    assert devices.async_get(gateway.id).via_device_id is None

    runtime.manager.definitions["immich"] = AppDefinition(mqtt={"host": "MQTT_HOST"})
    async_update_app_devices(hass, entry)
    assert devices.async_get(gateway.id).via_device_id == app.id
    assert devices.async_get(tv.id).via_device_id == gateway.id
    assert devices.async_get(other.id).via_device_id is None

    connection = MagicMock()
    websocket.ws_state(hass, connection, {"id": 1})
    immich = next(
        a
        for a in connection.send_result.call_args[0][1]["apps"]
        if a["key"] == "immich"
    )
    assert immich["entity_devices"] == [app.id, gateway.id, tv.id]
    own = len(er.async_entries_for_device(er.async_get(hass), app.id))
    assert immich["entities"] == own + 1


async def test__device_info_is_never_read(hass, entry):
    # newer Home Assistant has a dataclass there: no get and no item access
    runtime = entry.runtime_data
    app = runtime.docker.data.apps["immich"]
    devices = dr.async_get(hass)
    host = devices.async_get_device_by_identifier(
        entity.host_identifier(entry.entry_id), entry.entry_id
    )
    with patch.object(entity, "DeviceInfo", SimpleNamespace):
        info = entity.app_device_info(hass, entry, app)
        assert info.name == runtime.manager.display_name(app)
        assert info.via_device_id == host.id

        with patch.object(runtime.manager, "display_version", return_value="9.9"):
            entity.async_update_app_devices(hass, entry)

    device = devices.async_get_device_by_identifier(
        entity.app_identifier(entry.entry_id, "immich"), entry.entry_id
    )
    assert device.sw_version == "9.9" and device.name == info.name


JOB = """
  backup:
    image: backup:1
    restart: "no"
    x-docker-apps:
      job:
        schedule: {at: "02:15"}
"""


async def test__a_hand_written_job_gets_its_schedule_and_button(hass, entry, tmp_path):
    runtime = entry.runtime_data
    config = tmp_path / "config"
    (config / "automations.yaml").write_text("[]\n", encoding="utf-8")
    compose = tmp_path / "apps" / "immich" / "compose.yaml"
    compose.write_text(
        compose.read_text(encoding="utf-8") + JOB, encoding="utf-8", newline="\n"
    )
    await runtime.manager.async_refresh_definitions(runtime.docker.data)
    await runtime.schedules.async_sync(runtime.docker.data)
    await runtime.docker.async_refresh()
    await hass.async_block_till_done()

    assert (
        config / "blueprints" / "automation" / "docker_apps" / "run_job.yaml"
    ).exists()
    automations = (config / "automations.yaml").read_text(encoding="utf-8")
    assert "id: docker_apps_immich_backup" in automations
    assert "at: 02:15:00" in automations or "at: '02:15:00'" in automations
    assert runtime.manager.get("immich").schedules == {"backup": "made"}
    # made once: a second look changes nothing
    await runtime.schedules.async_sync(runtime.docker.data)
    assert (config / "automations.yaml").read_text(encoding="utf-8") == automations

    buttons = [i for i in entity_ids(hass, entry, "button") if "backup" in i]
    assert len(buttons) == 1
    app = runtime.docker.data.apps["immich"]
    definition = runtime.manager.definitions["immich"]
    (job,) = websocket.job_states(hass, runtime, app, definition)
    assert job["service"] == "backup" and job["schedule"]["at"] == "02:15"
    assert job["automation_id"] == "docker_apps_immich_backup"
    assert job["last"] is None

    # the app's status leaves the job out
    status = next(i for i in entity_ids(hass, entry, "sensor") if "immich_status" in i)
    assert hass.states.get(status).state == "running"


async def test__a_removed_schedule_leaves_no_automation(hass, entry, tmp_path):
    automations = tmp_path / "config" / "automations.yaml"
    automations.write_text("- id: docker_apps_immich_backup\n", encoding="utf-8")
    er.async_get(hass).async_get_or_create(
        "automation", "automation", "docker_apps_immich_backup"
    )
    schedules = entry.runtime_data.schedules
    assert schedules.entity_id("immich", "backup")
    await schedules.async_remove("immich", ["backup"])
    assert automations.read_text(encoding="utf-8").strip() == "[]"
    # installed again, its job has no schedule
    assert schedules.entity_id("immich", "backup") is None


async def test__a_failed_job_fires_an_event(hass, entry):
    events = []
    hass.bus.async_listen(f"{DOMAIN}_event", events.append)
    with pytest.raises(HomeAssistantError, match="has no job"):
        await call(hass, "run_job", app="immich", service="immich-server")

    await hass.async_block_till_done()
    assert events[-1].data["type"] == "job"
    assert events[-1].data["action"] == "failed"


async def test__variants_of_a_service_in_the_panel(hass, entry):
    runtime = entry.runtime_data
    runtime.manager._hardware = {"chip:rockchip"}
    app = parse_docker_apps_compose(PHOTOS, "repo")
    runtime.catalog.apps[app.id] = app

    async def ask(command, **data):
        connection = MagicMock()
        running = set(hass._background_tasks)
        command(hass, connection, {"id": 1, **data})
        await asyncio.gather(*(hass._background_tasks - running))
        connection.send_error.assert_not_called()
        return connection.send_result.call_args[0][1]

    def ml(services):
        return next(s for s in services if s["name"] == "ml")

    detail = await ask(websocket.ws_store_app, app_id=app.id)
    assert [v["name"] for v in ml(detail["services"])["variants"]] == [
        "default",
        "rockchip",
    ]
    assert ml(detail["services"])["detected"] == "rockchip"
    assert detail["ports"]["variants_access"]["ml"]["rockchip"]

    await call(hass, "install", store_app=app.id, variants={"ml": "default"})
    await hass.async_block_till_done()
    row = ml(await ask(websocket.ws_app_services, app="photos"))
    assert (
        row["variant"] == "default"
        and "Device /dev/dri" in (row["variants"][1]["access"])
    )
    assert [v["key"] for v in row["variants"][1]["variables"]] == ["THREADS"]

    with pytest.raises(HomeAssistantError, match="/dev/dri"):
        await call(hass, "set_services", app="photos", variants={"ml": "rockchip"})

    await call(
        hass,
        "set_services",
        app="photos",
        variants={"ml": "rockchip"},
        allow_host_access=True,
    )
    await hass.async_block_till_done()
    assert ml((await ask(websocket.ws_app_about, app="photos"))["services"])[
        "variant"
    ] == ("rockchip")
    await runtime.manager.async_refresh_definitions(runtime.docker.data)
    state = await ask(websocket.ws_state)
    photos = next(a for a in state["apps"] if a["key"] == "photos")
    assert photos["variants"] == {"ml-rknn": {"of": "ml", "name": "rockchip"}}
    assert {c["service"] for c in photos["containers"]} == {"web", "ml-rknn"}
