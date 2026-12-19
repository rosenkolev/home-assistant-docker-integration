"""Variants of a service: one for the host's chip or GPU runs in its place.

Each variant is a service of its own in the compose file, as it can need other
devices and settings than the service it replaces. Its `x-docker-apps.variant`
names that service and the hardware it is for (`when: chip:rockchip`). The
hardware is read on the Docker host: its architecture and runtimes from Docker,
the board from the device tree, GPUs from /sys/class/drm and devices from /dev.
"""

# cspell:words acpi asound kcore powercap rknpu rockchip

from __future__ import annotations

import re

from ._definition import DEFAULT_VARIANT, AppDefinition

ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm"}
GPU_VENDORS = {"0x10de": "nvidia", "0x1002": "amd", "0x8086": "intel"}
# devices that show a GPU or NPU without a PCI vendor
DEVICE_HINTS = {"rknpu": "gpu:rockchip", "kfd": "gpu:amd", "nvidia0": "gpu:nvidia"}

# What Docker hides from a container, but for /sys/firmware: the device tree with the
# name of the chip is in it, and the helper container only reads.
PROBE_MASKED_PATHS = [
    "/proc/acpi",
    "/proc/asound",
    "/proc/interrupts",
    "/proc/kcore",
    "/proc/keys",
    "/proc/latency_stats",
    "/proc/sched_debug",
    "/proc/scsi",
    "/proc/timer_list",
    "/proc/timer_stats",
    "/sys/devices/virtual/powercap",
]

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


def choose_variant(
    definition: AppDefinition, service: str, facts: set[str] | None
) -> str:
    """The first variant of a service whose hardware the host has, else the default."""
    for name, member in definition.groups[service].items():
        variant = definition.services[member].variant
        if variant and facts and any(need in facts for need in variant.when):
            return name

    return DEFAULT_VARIANT


def variant_info(
    definition: AppDefinition,
    service: str,
    images: dict[str, str | None],
    facts: set[str] | None,
    language: str | None = None,
) -> dict:
    """The variants of a service for the panel, and the one for this host. `fits` is
    None when the host's hardware can't be read."""
    variants = []
    for name, member in definition.groups[service].items():
        own = definition.services[member]
        when = own.variant.when if own.variant else []
        variants.append(
            {
                "name": name,
                "service": member,
                "image": images.get(member),
                "description": own.text(language),
                "when": when,
                "fits": not when or (None if facts is None else bool(facts & {*when})),
            }
        )

    return {
        "variants": variants,
        "detected": choose_variant(definition, service, facts),
    }


def stopped_variants(definition: AppDefinition, on: set[str]) -> set[str]:
    """The services of every variant group that don't run."""
    members = {s for group in definition.groups.values() for s in group.values()}
    return members - on
