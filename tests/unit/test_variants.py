"""Image variants: the build of an image for the host's chip or GPU."""

# cspell:words rknpu rockchip tensorrt

from custom_components.docker_apps._compose import load_yaml
from custom_components.docker_apps._definition import Variant, parse_definition
from custom_components.docker_apps._store import parse_docker_apps_compose
from custom_components.docker_apps._variants import (
    apply_variant,
    base_tag,
    choose_variant,
    hardware_facts,
    probe_found_device,
    variant_image,
)
from tests.unit.test_store_install import manager  # noqa: F401 (fixture)

VARIANTS = [
    Variant(name="rockchip", tag="{tag}-rockchip", when=["chip:rockchip"]),
    Variant(name="tensorrt", tag="{tag}-tensorrt", when=["gpu:nvidia"]),
    Variant(name="rocm", tag="{tag}-rocm", when=["gpu:amd"]),
    Variant(name="default"),
]
FRIGATE = """
x-docker-apps:
  title: Frigate
  variants:
    - name: rockchip
      tag: "{tag}-rockchip"
      when: chip:rockchip
    - name: tensorrt
      tag: "{tag}-tensorrt"
      when: [gpu:nvidia]
    - name: default
services:
  frigate:
    image: ghcr.io/blakeblackshear/frigate:0.14.1
"""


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


def test__the_first_variant_for_the_hardware_wins():
    assert choose_variant(VARIANTS, {"chip:rockchip"}).name == "rockchip"
    assert choose_variant(VARIANTS, {"gpu:nvidia", "gpu:amd"}).name == "tensorrt"
    # none fits: the one for any host
    assert choose_variant(VARIANTS, {"arch:amd64"}).name == "default"
    assert choose_variant(VARIANTS[:1], {"arch:amd64"}) is None


def test__another_variant_keeps_the_version():
    image = "ghcr.io/blakeblackshear/frigate:0.14.1-rockchip"
    assert base_tag("0.14.1-rockchip", VARIANTS) == "0.14.1"
    assert variant_image(image, VARIANTS, VARIANTS[1]).endswith(":0.14.1-tensorrt")
    assert variant_image(image, VARIANTS, VARIANTS[3]).endswith(":0.14.1")
    # a pinned digest or a variable is left as it is
    pinned = "frigate:0.14.1@sha256:abc"
    assert variant_image(pinned, VARIANTS, VARIANTS[1]) == pinned
    assert variant_image("frigate:${TAG}", VARIANTS, VARIANTS[1]) == "frigate:${TAG}"


def test__the_definition_reads_variants_and_refuses_bad_ones():
    definition = parse_definition(load_yaml(FRIGATE))
    assert [v.name for v in definition.variants] == ["rockchip", "tensorrt", "default"]
    assert definition.variants[0].when == ["chip:rockchip"]
    assert "variants" not in definition.info
    bad = parse_definition(
        {
            "x-docker-apps": {
                "variants": [
                    {"name": "a", "tag": "no-placeholder"},
                    {"name": "b", "when": "cpu:fast"},
                    {"name": "c"},
                    {"name": "c"},
                ]
            }
        }
    )
    assert [v.name for v in bad.variants] == ["c"]
    assert len(bad.problems) == 3


def test__apply_variant_to_a_compose_file():
    data = load_yaml(FRIGATE)
    variants = parse_definition(data).variants
    assert apply_variant(data, variants, "rockchip")
    assert data["services"]["frigate"]["image"].endswith(":0.14.1-rockchip")
    assert not apply_variant(data, variants, "missing")


async def test__install_picks_the_variant_of_the_host(manager, tmp_path):  # noqa: F811
    async def probe(device=None):
        return "compatible=rockchip,rk3588"

    manager.async_probe = probe
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(FRIGATE, "repo"), data=data
    )
    container = next(iter(manager.client.containers.values()))
    assert container["Image"].endswith(":0.14.1-rockchip")
    folder = tmp_path / "apps" / "frigate"
    override = load_yaml((folder / "compose.override.yaml").read_text("utf-8"))
    assert override["x-docker-apps"]["variant"] == "rockchip"

    # an update keeps it, also on a host whose hardware reads otherwise now
    manager._hardware = {"gpu:nvidia"}
    newer = parse_docker_apps_compose(FRIGATE.replace("0.14.1", "0.15.0"), "repo")
    await manager.async_install_store_app(
        newer,
        app_key="frigate",
        is_update=True,
        data=await manager.client.async_fetch(),
    )
    images = [c["Image"] for c in manager.client.containers.values()]
    assert images == ["ghcr.io/blakeblackshear/frigate:0.15.0-rockchip"]


async def test__the_user_chooses_another_variant(manager, tmp_path):  # noqa: F811
    manager._hardware = {"chip:rockchip"}
    data = await manager.client.async_fetch()
    await manager.async_install_store_app(
        parse_docker_apps_compose(FRIGATE, "repo"), data=data, variant="default"
    )
    container = next(iter(manager.client.containers.values()))
    assert container["Image"].endswith(":0.14.1")

    data = await manager.client.async_fetch()
    await manager.async_refresh_definitions(data)
    await manager.async_set_variant(data.apps["frigate"], "tensorrt", data)
    folder = tmp_path / "apps" / "frigate"
    assert "0.14.1-tensorrt" in (folder / "compose.yaml").read_text("utf-8")
    override = load_yaml((folder / "compose.override.yaml").read_text("utf-8"))
    assert override["x-docker-apps"]["variant"] == "tensorrt"
    images = [c["Image"] for c in manager.client.containers.values()]
    assert images == ["ghcr.io/blakeblackshear/frigate:0.14.1-tensorrt"]
    # the earlier variant can be rolled back to
    assert manager.history_versions("frigate")
