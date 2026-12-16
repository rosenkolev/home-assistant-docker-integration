"""Image variants: the build of an image for the host's chip or GPU.

An app lists its variants in `x-docker-apps.variants`, each with a tag template
(`{tag}-rockchip`) and the hardware it is for (`when: chip:rockchip`). The
hardware is read on the Docker host: its architecture and runtimes from Docker,
the board from the device tree, GPUs from /sys/class/drm and devices from /dev.
"""

# cspell:words rknpu rockchip

from __future__ import annotations

import re

from ._definition import Variant
from ._models import split_image

ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm"}
GPU_VENDORS = {"0x10de": "nvidia", "0x1002": "amd", "0x8086": "intel"}
# devices that show a GPU or NPU without a PCI vendor
DEVICE_HINTS = {"rknpu": "gpu:rockchip", "kfd": "gpu:amd", "nvidia0": "gpu:nvidia"}

# Run in a helper container (or read in Home Assistant's own when it is the host):
# each line is name=value. /dev of the host is mounted at /host/dev.
PROBE_SCRIPT = (
    "printf 'compatible=%s\\n' \"$(tr '\\000' ' ' < /proc/device-tree/compatible "
    '2>/dev/null)"; '
    "for f in /sys/class/drm/*/device/vendor; do "
    '[ -r "$f" ] && printf \'vendor=%s\\n\' "$(cat "$f")"; done; '
    "for d in /host/dev/* /host/dev/dri/*; do "
    '[ -e "$d" ] && printf \'dev=%s\\n\' "${d#/host/dev/}"; done; '
    'if [ -n "$DEVICE" ]; then [ -e "/host$DEVICE" ] && echo device=yes; fi; true'
)


def hardware_facts(info: dict, probe: str) -> set[str]:
    """What the host has, as variant conditions: arch:arm64, chip:rockchip,
    chip:rk3588, gpu:nvidia, ..."""
    facts = set()
    arch = str(info.get("Architecture") or "")
    facts.add(f"arch:{ARCHITECTURES.get(arch, arch)}")
    if "nvidia" in (info.get("Runtimes") or {}):
        facts.add("gpu:nvidia")

    for line in probe.splitlines():
        name, _, value = line.strip().partition("=")
        if name == "compatible":
            # rockchip,rk3588-orangepi rockchip,rk3588: the maker and the chip
            for item in value.split():
                maker, _, chip = item.partition(",")
                if chip and maker.isalnum():
                    facts.add(f"chip:{maker.lower()}")
                    if re.fullmatch(r"[a-z]+\d+[a-z0-9]*", chip.lower()):
                        facts.add(f"chip:{chip.lower()}")
        elif name == "vendor" and (vendor := GPU_VENDORS.get(value.lower())):
            facts.add(f"gpu:{vendor}")
        elif name == "dev" and (hint := DEVICE_HINTS.get(value)):
            facts.add(hint)

    return facts


def probe_found_device(probe: str) -> bool:
    return any(line.strip() == "device=yes" for line in probe.splitlines())


def choose_variant(variants: list[Variant], facts: set[str]) -> Variant | None:
    """The first variant whose hardware the host has, else the one for any host
    (no `when`); None when neither."""
    for variant in variants:
        if variant.when and any(w in facts for w in variant.when):
            return variant

    return next((v for v in variants if not v.when), None)


def _template_pattern(template: str) -> re.Pattern:
    before, _, after = template.partition("{tag}")
    return re.compile(f"^{re.escape(before)}(.+?){re.escape(after)}$")


def base_tag(tag: str, variants: list[Variant]) -> str:
    """The tag without the variant: 0.14.1 of 0.14.1-rockchip. The template with
    the most text around {tag} that fits wins, so -rockchip is not read as part
    of the version of the plain {tag}."""
    for template in sorted(
        {v.tag for v in variants}, key=lambda t: len(t) - len("{tag}"), reverse=True
    ):
        if match := _template_pattern(template).match(tag):
            return match[1]

    return tag


def variant_image(image: str, variants: list[Variant], target: Variant) -> str:
    """The image of another variant: the same version, the target's tag."""
    name, tag, digest = split_image(image)
    if digest or not tag or "$" in tag:
        return image  # pinned by digest, or set by a variable: left as it is

    return f"{name}:{target.tag.replace('{tag}', base_tag(tag, variants))}"


def variant_services(variant: Variant, services: list[str]) -> list[str]:
    return [s for s in services if variant.services is None or s in variant.services]


def apply_variant(data: dict, variants: list[Variant], name: str | None) -> bool:
    """Give the services of a compose file (a dict) the images of a variant;
    True when one changed."""
    target = next((v for v in variants if v.name == name), None)
    services = data.get("services") if isinstance(data, dict) else None
    if target is None or not isinstance(services, dict):
        return False

    changed = False
    for service in variant_services(target, list(services)):
        spec = services[service]
        if isinstance(spec, dict) and isinstance(spec.get("image"), str):
            image = variant_image(spec["image"], variants, target)
            changed |= image != spec["image"]
            spec["image"] = image

    return changed
