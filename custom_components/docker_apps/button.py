"""App restart button, and a Run button per job."""

from __future__ import annotations

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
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
    _async_add_job_buttons(entry, async_add_entities)


@callback
def _async_add_job_buttons(
    entry: DockerAppsConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """A Run button for each job, also for jobs an app gets later."""
    runtime = entry.runtime_data
    added: set[tuple[str, str]] = set()

    @callback
    def add_new() -> None:
        jobs = {
            (key, service)
            for key in runtime.docker.data.apps
            for service in runtime.manager.jobs_of(key)
        }
        if new := jobs - added:
            added.update(new)
            async_add_entities(
                JobRunButton(runtime.docker, entry, key, service)
                for key, service in sorted(new)
            )

    add_new()
    entry.async_on_unload(runtime.docker.async_add_listener(add_new))
    runtime.app_removed.append(
        lambda key: added.difference_update({job for job in added if job[0] == key})
    )


class AppRestartButton(AppEntity, ButtonEntity):
    _attr_device_class = ButtonDeviceClass.RESTART

    def __init__(self, coordinator, entry, app_key):
        super().__init__(coordinator, entry, app_key, "restart")

    async def async_press(self) -> None:
        await self._async_app_action("restart")


class JobRunButton(AppEntity, ButtonEntity):
    """Runs a job now. The press waits for the job: an automation that presses
    it goes on when the job is done."""

    def __init__(self, coordinator, entry, app_key, service):
        super().__init__(coordinator, entry, app_key, f"job_{service}")
        self.service = service
        self._attr_translation_key = "run_job"
        self._attr_translation_placeholders = {"job": service}
        self._attr_icon = "mdi:play-circle-outline"

    @property
    def available(self) -> bool:
        return super().available and self.service in self.runtime.manager.jobs_of(
            self.app_key
        )

    async def async_press(self) -> None:
        # the action: admins only, and the job's failure event
        await self.hass.services.async_call(
            "docker_apps",
            "run_job",
            {"app": self.app_key, "service": self.service},
            blocking=True,
            context=self._context,
        )
