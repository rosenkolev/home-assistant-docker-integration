"""Variants of a service: one for the host's chip or GPU runs in its place."""

# cspell:words kcore radxa rknn rknpu rockchip

from pathlib import Path

import pytest

from custom_components.docker_apps import apps as apps_module
from custom_components.docker_apps._compose import (
    depends_on,
    load_model,
    load_yaml,
    service_networks,
)
from custom_components.docker_apps._definition import parse_definition
from custom_components.docker_apps._docker_client import DockerError
from custom_components.docker_apps._store import (
    parse_docker_apps_compose,
    service_notes,
)
from custom_components.docker_apps._variants import (
    choose_variant,
    hardware_facts,
    probe_found_device,
)
from custom_components.docker_apps.apps import (
    AppError,
    HostAccessError,
    service_list,
)
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

# the variant takes the container name and the folder from the service it extends
PHOTOS = """
x-docker-apps:
  title: Photos
  main: web
  variables:
    - { key: THREADS, label: NPU threads, service: ml-rknn, required: true, default: "1" }
services:
  web:
    image: photos:1
    depends_on:
      ml: { condition: service_started, required: false }
  ml:
    image: ml:1
    container_name: photos_ml
    environment: { TZ: UTC }
    x-docker-apps:
      description: Smart search
      optional: true
  ml-rknn:
    extends: ml
    image: ml:1-rknn
    environment: { THREADS: "${THREADS:-1}" }
    devices: ["/dev/dri:/dev/dri"]
    security_opt: [apparmor=unconfined]
    x-docker-apps:
      description: Smart search on the NPU
      variant: { of: ml, name: rockchip, when: chip:rockchip }
"""
ACCESS = ["Device /dev/dri", "Security profile off (apparmor=unconfined)"]


def services_of(apps) -> dict[str, str]:
    """{service: container name}"""
    return {
        c["Labels"]["com.docker.compose.service"]: c["Names"][0][1:]
        for c in apps.client.containers.values()
    }


def package(text: str = PHOTOS):
    return parse_docker_apps_compose(text, "repo")


async def install(apps, text: str = PHOTOS, **options):
    data = await apps.client.async_fetch()
    return await apps.async_install_store_app(package(text), data=data, **options)


async def update(apps, text: str, **options):
    data = await apps.client.async_fetch()
    await apps.async_refresh_definitions(data)
    await apps.async_install_store_app(
        package(text), app_key="photos", is_update=True, data=data, **options
    )


async def switch(apps, services=None, **options):
    data = await apps.client.async_fetch()
    await apps.async_set_services(data.apps["photos"], services or {}, data, **options)


async def rows(apps) -> dict[str, dict]:
    data = await apps.client.async_fetch()
    return {s["name"]: s for s in await apps.async_services(data.apps["photos"])}


# --- the host's hardware ---


def test__hardware_facts():
    probe = (
        "compatible=xunlong,orangepi-5 rockchip,rk3588\n"
        "vendor=0x1002\n"
        "dev=rknpu\n"
        "dev=renderD128\n"
    )
    facts = hardware_facts({"Architecture": "aarch64", "Runtimes": {"runc": {}}}, probe)
    assert {"arch:arm64", "chip:rockchip", "chip:rk3588", "gpu:amd"} <= facts
    assert "gpu:rockchip" in facts  # its NPU
    assert "gpu:nvidia" not in facts
    nvidia = hardware_facts({"Architecture": "x86_64", "Runtimes": {"nvidia": {}}}, "")
    assert nvidia == {"arch:amd64", "gpu:nvidia"}


def test__probe_found_device():
    assert probe_found_device("dev=ttyUSB0\ndevice=yes")
    assert not probe_found_device("dev=ttyUSB0")


async def test__the_helper_container_can_read_the_chip(manager, monkeypatch):  # noqa: F811
    """Docker hides /sys/firmware, where the device tree is, unless it is told not to."""
    created = []
    create = manager.client.async_container_create

    async def record(name, config):
        created.append(config["HostConfig"])
        return await create(name, config)

    async def run(id, action):  # the script ends at once
        manager.client._get(id)["State"] = "exited"

    monkeypatch.setattr(manager.client, "async_container_create", record)
    monkeypatch.setattr(manager.client, "async_container_action", run)
    manager.client.add_image("home-assistant")
    manager.self_inspect = {"Config": {"Image": "home-assistant"}}
    manager.client.logs = "compatible=radxa,rock-5b-plus rockchip,rk3588\n"
    assert {"chip:rockchip", "chip:rk3588"} <= await manager.async_hardware()
    (host,) = created
    assert "/proc/kcore" in host["MaskedPaths"]
    assert not any(path.startswith("/sys/firmware") for path in host["MaskedPaths"])
    assert not host.get("Privileged") and host["NetworkMode"] == "none"
    assert not manager.client.containers  # removed again


# --- the definition ---


def test__the_definition_groups_the_variants_of_a_service():
    definition = parse_definition(load_yaml(PHOTOS))
    assert definition.problems == []
    assert definition.groups == {"ml": {"default": "ml", "rockchip": "ml-rknn"}}
    # off until it is chosen, without saying so
    assert not definition.services["ml-rknn"].enabled
    assert choose_variant(definition, "ml", {"chip:rockchip"}) == "rockchip"
    assert choose_variant(definition, "ml", {"arch:amd64"}) == "default"
    assert choose_variant(definition, "ml", None) == "default"


@pytest.mark.parametrize(
    ("variant", "problem"),
    [
        ("{ of: nothing, name: a, when: chip:a }", "not a service that can have"),
        ("{ of: other, name: a, when: chip:a }", "not a service that can have"),
        ("{ of: web, name: a, when: chip:a }", r"main service \(web\)"),
        ("{ of: ml, name: default, when: chip:a }", "name default is taken"),
        ("{ of: ml, name: rockchip, when: chip:a }", "name rockchip is taken"),
        ("{ of: ml, name: a, when: cpu:fast }", "not a condition like chip:rockchip"),
        ("{ of: ml, name: a }", "required key"),
    ],
)
def test__a_wrong_variant_is_named_and_stays_off(variant, problem):
    text = PHOTOS + (
        f"  bad:\n    image: ml:1-bad\n    x-docker-apps: {{ variant: {variant} }}\n"
        "  other:\n    image: ml:1-other\n"
        "    x-docker-apps: { variant: { of: ml, name: other, when: chip:b } }\n"
    )
    definition = parse_definition(load_yaml(text))
    assert len(definition.problems) == 1
    with pytest.raises(AssertionError, match=problem):
        raise AssertionError(definition.problems[0])

    # it would run next to the service it replaces
    assert definition.services["bad"].optional
    assert not definition.services["bad"].enabled


# --- the compose files ---


def load(override: str = "", text: str = PHOTOS):
    files = {"/a/compose.yaml": text}
    if override:
        files["/a/compose.override.yaml"] = override

    return load_model("photos", "/a", files, "")


ROCKCHIP_ON = "services:\n  ml: { profiles: [off] }\n  ml-rknn: { profiles: !reset }\n"


def test__a_service_stays_on_when_the_one_it_extends_is_turned_off():
    model = load(ROCKCHIP_ON)
    assert set(model.services) == {"web", "ml-rknn"}
    assert model.services["ml-rknn"]["container_name"] == "photos_ml"
    assert set(model.services["ml-rknn"]["environment"]) == {"TZ", "THREADS"}


def test__the_variant_takes_the_place_of_the_service():
    model = load(ROCKCHIP_ON)
    assert depends_on(model.services["web"]) == {"ml-rknn": "service_started"}
    networks = service_networks(model, model.services["ml-rknn"])
    assert networks["photos_default"]["Aliases"] == ["ml"]


def test__the_variants_show_as_one_service():
    by_name = {s["name"]: s for s in service_list(load(ROCKCHIP_ON), None, set())}
    assert set(by_name) == {"web", "ml"}
    row = by_name["ml"]
    assert (row["on"], row["variant"], row["image"]) == (True, "rockchip", "ml:1-rknn")
    assert row["optional"] and row["detected"] == "default"
    assert [(v["name"], v["fits"]) for v in row["variants"]] == [
        ("default", True),
        ("rockchip", False),
    ]
    # the same before the install
    notes = service_notes(package().compose, None, {"chip:rockchip"})
    assert [s["name"] for s in notes] == ["web", "ml"]
    assert notes[1]["detected"] == "rockchip"
    assert notes[1]["variants"][1]["service"] == "ml-rknn"


def test__a_service_that_is_always_on_stays_so_while_a_variant_runs():
    model = load(ROCKCHIP_ON, PHOTOS.replace("      optional: true\n", ""))
    row = next(s for s in service_list(model) if s["name"] == "ml")
    assert row["on"] and not row["optional"]


# --- install ---


async def test__install_runs_the_variant_for_the_host(manager):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    with pytest.raises(HostAccessError, match="/dev/dri"):
        await install(manager)

    await install(manager, allow_host_access=True, allowed_access=ACCESS)
    assert services_of(manager) == {"web": "photos-web-1", "ml-rknn": "photos_ml"}
    assert manager.get("photos").store["access"] == ACCESS


async def test__another_host_gets_the_default_without_the_access(manager):  # noqa: F811
    manager._hardware = {"arch:amd64"}
    await install(manager)
    assert services_of(manager) == {"web": "photos-web-1", "ml": "photos_ml"}


async def test__the_user_chooses_a_variant_or_none_on_install(manager):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    for options, error in (
        ({"variants": {"ml": "cuda"}}, "ml has no variant cuda; it has default, rock"),
        ({"variants": {"web": "cuda"}}, "web has no variants"),
        ({"services": {"ml-rknn": True}}, "is the rockchip variant of ml"),
    ):
        with pytest.raises(AppError, match=error):
            await install(manager, **options)

    # a service that is off needs no access
    await install(manager, services={"ml": False})
    assert set(services_of(manager)) == {"web"}


async def test__the_dialog_knows_what_each_variant_adds(manager):  # noqa: F811
    data = await manager.client.async_fetch()
    ports = await manager.async_check_ports(package(), data)
    assert ports["access"] == []
    assert ports["variants_access"] == {"ml": {"default": [], "rockchip": ACCESS}}


# --- update ---


async def test__an_update_keeps_the_variant(manager):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    await install(manager, variants={"ml": "default"})
    await update(manager, PHOTOS.replace("ml:1", "ml:2"))
    assert set(services_of(manager)) == {"web", "ml"}


async def test__an_update_to_variants_keeps_what_ran(manager):  # noqa: F811
    """Before they were variants both were optional services with a switch."""
    before = PHOTOS.replace(
        "      variant: { of: ml, name: rockchip, when: chip:rockchip }\n",
        "      optional: true\n      enabled: false\n",
    ).replace(
        "    image: ml:1-rknn\n", "    image: ml:1-rknn\n    container_name: ml_r\n"
    )
    manager._hardware = set()
    allow = {"allow_host_access": True}
    await install(manager, before, services={"ml": False, "ml-rknn": True}, **allow)
    await update(manager, PHOTOS, **allow)
    assert services_of(manager)["ml-rknn"] == "photos_ml"
    assert "ml" not in services_of(manager)


async def test__when_both_ran_the_update_stops_the_default(manager):  # noqa: F811
    before = PHOTOS.replace(
        "      variant: { of: ml, name: rockchip, when: chip:rockchip }\n",
        "      optional: true\n      enabled: false\n",
    ).replace(
        "    image: ml:1-rknn\n", "    image: ml:1-rknn\n    container_name: ml_r\n"
    )
    allow = {"allow_host_access": True}
    await install(manager, before, services={"ml-rknn": True}, **allow)
    assert {"ml", "ml-rknn"} <= set(services_of(manager))
    await update(manager, PHOTOS, **allow)
    assert services_of(manager) == {"web": "photos-web-1", "ml-rknn": "photos_ml"}


async def test__a_variant_that_is_gone_gives_its_place_back(manager):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    await install(manager, allow_host_access=True)
    await update(manager, PHOTOS[: PHOTOS.index("  ml-rknn:")].replace(":1", ":2"))
    assert set(services_of(manager)) == {"web", "ml"}


# --- switch ---


async def test__a_switch_takes_over_the_container_name(manager):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    await install(manager, variants={"ml": "default"})
    with pytest.raises(HostAccessError, match="/dev/dri"):
        await switch(manager, variants={"ml": "rockchip"})

    assert set(services_of(manager)) == {"web", "ml"}
    await switch(manager, variants={"ml": "rockchip"}, allow_host_access=True)
    assert services_of(manager) == {"web": "photos-web-1", "ml-rknn": "photos_ml"}
    assert manager.get("photos").store["access"] == ACCESS

    await switch(manager, variants={"ml": "default"})
    assert services_of(manager) == {"web": "photos-web-1", "ml": "photos_ml"}


async def test__turned_on_again_it_runs_the_variant_of_the_host(manager):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    await install(manager, allow_host_access=True)
    await switch(manager, {"ml": False})
    assert set(services_of(manager)) == {"web"}
    assert (await rows(manager))["ml"]["variant"] is None
    with pytest.raises(AppError, match="ml is off"):
        await switch(manager, variants={"ml": "default"})

    await switch(manager, {"ml": True}, allow_host_access=True)
    assert set(services_of(manager)) == {"web", "ml-rknn"}


async def test__one_that_does_not_start_is_undone(manager, monkeypatch):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    await install(manager, variants={"ml": "default"})
    act = manager.client.async_container_action

    async def refuse(id, action):
        labels = manager.client._get(id)["Labels"]
        if action == "start" and labels["com.docker.compose.service"] == "ml-rknn":
            raise DockerError(500, "no such device")

        await act(id, action)

    monkeypatch.setattr(manager.client, "async_container_action", refuse)
    with pytest.raises(AppError, match="no such device"):
        await switch(manager, variants={"ml": "rockchip"}, allow_host_access=True)

    assert services_of(manager) == {"web": "photos-web-1", "ml": "photos_ml"}
    assert all(c["State"] == "running" for c in manager.client.containers.values())
    assert (await rows(manager))["ml"]["variant"] == "default"
    assert manager.get("photos").store["access"] == []


@pytest.mark.parametrize("restarts", [False, True])
async def test__a_variant_that_crashes_a_moment_later_is_undone(
    manager,  # noqa: F811
    monkeypatch,
    restarts,
):
    """It is up at the first look; with a restart policy also at the second."""
    manager._hardware = {"chip:rockchip"}
    await install(manager, variants={"ml": "default"})
    inspect = manager.client.async_container_inspect
    crashed = set()

    async def moment(_):
        for id, c in manager.client.containers.items():
            if c["Labels"]["com.docker.compose.service"] == "ml-rknn":
                crashed.add(id)
                if not restarts:
                    c |= {"State": "exited", "Status": "Exited (3) 1 second ago"}

    async def count(id):
        return await inspect(id) | {"RestartCount": int(restarts and id in crashed)}

    monkeypatch.setattr(apps_module.asyncio, "sleep", moment)
    monkeypatch.setattr(manager.client, "async_container_inspect", count)
    with pytest.raises(AppError, match="ml-rknn stopped"):
        await switch(manager, variants={"ml": "rockchip"}, allow_host_access=True)

    assert services_of(manager) == {"web": "photos-web-1", "ml": "photos_ml"}


async def test__a_variant_that_stops_again_is_undone(manager, monkeypatch):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    await install(manager, variants={"ml": "default"})
    act = manager.client.async_container_action

    async def crash(id, action):
        await act(id, action)
        container = manager.client._get(id)
        service = container["Labels"]["com.docker.compose.service"]
        if action == "start" and service == "ml-rknn":
            container |= {"State": "exited", "Status": "Exited (1) 1 second ago"}

    monkeypatch.setattr(manager.client, "async_container_action", crash)
    with pytest.raises(AppError, match="ml-rknn stopped"):
        await switch(manager, variants={"ml": "rockchip"}, allow_host_access=True)

    assert services_of(manager) == {"web": "photos-web-1", "ml": "photos_ml"}


async def test__the_example_in_the_reference_works(manager):  # noqa: F811
    text = (Path(__file__).parents[2] / "docs" / "REFERENCE.md").read_text("utf-8")
    example = text.split("### Variants of a service")[1].split("```")[1]
    app = package("x-docker-apps: { title: Photos }\n" + example.removeprefix("yaml"))
    assert parse_definition(load_yaml(app.compose)).problems == []
    manager._hardware = {"chip:rockchip"}
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(app, data=data, allow_host_access=True)
    assert services_of(manager) == {
        "immich-server": "photos-immich-server-1",
        "immich-machine-learning-rknn": "immich_machine_learning",
    }
