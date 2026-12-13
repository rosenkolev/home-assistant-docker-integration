"""App restart button."""

from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import DockerAppsConfigEntry
from .entity import AppEntity, async_add_app_entities

# see switch.py: a restart can wait for the apps it requires
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DockerAppsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    entry.runtime_data.app_entities.register(Platform.BUTTON, async_add_entities)
    if entry.runtime_data.read_only:
        return

    async_add_app_entities(
        entry,
        async_add_entities,
        lambda key: [AppRestartButton(entry.runtime_data.docker, entry, key)],
    )


class AppRestartButton(AppEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART

    def __init__(self, coordinator, entry, app_key):
        super().__init__(coordinator, entry, app_key, "restart")

    async def async_press(self) -> None:
        await self._async_app_action("restart")
