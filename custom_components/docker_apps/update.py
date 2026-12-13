"""Update entity per managed app: one package update for all its containers."""

from __future__ import annotations

from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from ._docker_client import DockerError
from .apps import AppError, AppUpdate, UpdateKeptError, notify_update_kept
from .const import DOMAIN
from .coordinator import DockerAppsConfigEntry
from .entity import AppEntity, app_unique_id
from .services import refresh_disk

# apps update side by side; the app lock keeps one operation per app
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DockerAppsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Keep one update entity per managed app, also when Managed is switched."""
    runtime = entry.runtime_data
    added: set[str] = set()

    @callback
    def sync() -> None:
        # apps vanish for a moment while they are recreated, so only Managed decides
        managed = {k for k, s in runtime.manager.settings.items() if s.managed}
        new = (managed & runtime.docker.data.apps.keys()) - added
        async_add_entities(AppUpdateEntity(runtime.updates, entry, k) for k in new)
        registry = er.async_get(hass)
        for key in added - managed:
            unique_id = app_unique_id(entry.entry_id, key, "update")
            if entity_id := registry.async_get_entity_id("update", DOMAIN, unique_id):
                registry.async_remove(entity_id)

        added.intersection_update(managed)
        added.update(new)

    sync()
    entry.async_on_unload(runtime.manager.add_listener(sync))
    entry.async_on_unload(runtime.docker.async_add_listener(sync))
    runtime.app_removed.append(added.discard)


class AppUpdateEntity(AppEntity, UpdateEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, entry, app_key):
        super().__init__(coordinator, entry, app_key, "update")
        self._attr_supported_features = UpdateEntityFeature.RELEASE_NOTES
        if not self.runtime.read_only:
            self._attr_supported_features |= (
                UpdateEntityFeature.INSTALL
                | UpdateEntityFeature.PROGRESS
                | UpdateEntityFeature.SPECIFIC_VERSION
            )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.runtime.manager.add_listener(self.async_write_ha_state)
        )

    @property
    def _update(self) -> AppUpdate | None:
        return (self.coordinator.data or {}).get(self.app_key)

    @property
    def title(self) -> str | None:
        update = self._update
        return update.store_app.name if update and update.store_app else self.app_key

    @property
    def installed_version(self) -> str | None:
        return self._update.installed_version if self._update else None

    @property
    def latest_version(self) -> str | None:
        update = self._update
        if update is None:
            return None

        return update.latest_version if update.has_update else update.installed_version

    @property
    def release_summary(self) -> str | None:
        update = self._update
        if update and update.error:
            return f"Update check failed: {update.error}"[:255]

        return update.summary()[:255] if update and update.has_update else None

    @property
    def release_url(self) -> str | None:
        update = self._update
        if update and update.store_app:
            return update.store_app.source or update.store_app.website

        return None

    @property
    def in_progress(self) -> bool:
        return self.app_key in self.runtime.manager.busy

    @property
    def update_percentage(self) -> float | None:
        return self.runtime.manager.progress.get(self.app_key)

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        # versions can carry notes like "v2.1.0 (+1 image)"; the check already knows
        return bool(self._update and self._update.has_update)

    async def async_release_notes(self) -> str | None:
        update = self._update
        if update is None:
            return None

        lines = []
        if update.store_app is not None:
            lines.append(f"**{update.store_app.name} {update.latest_version}**")
            if update.release_notes:
                lines += ["", update.release_notes]
            else:
                lines += ["", "No release notes for this update."]
                if page := update.store_app.website or update.store_app.source:
                    lines[-1] += f" [Open the app's web page]({page})"

        if update.blocked:
            lines += [f"**On hold:** {update.blocked}", ""]

        if update.targets:
            lines += ["| Service | Installed | New |", "| --- | --- | --- |"]
            lines += [
                f"| {s.service}{' (required)' if s.required else ''} | {s.current} | {s.latest} |"
                for s in update.targets
            ]

        untracked = [
            f"{s.service} ({s.current}{f', {s.latest} available' if s.has_update else ''})"
            for s in update.kept
        ]
        if untracked:
            lines += ["", "Not tracked, kept as they are: " + ", ".join(untracked)]

        if history := self.runtime.manager.history_versions(self.app_key):
            lines += ["", f"Rollback available to: {', '.join(history)}"]

        return "\n".join(lines) or None

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        # admins only: HA registers update.install, skip and clear_skipped so
        manager = self.runtime.manager
        history = manager.history_versions(self.app_key)
        if self.app is None:
            raise HomeAssistantError(f"app {self.app_key} is not running on Docker")

        # a version with a backup is put back from it, also the latest one: the
        # backup has the user's edits (rolling forward after a rollback). Also the
        # version shown as installed: after an update that failed but was kept,
        # that is the version before it until the next check
        put_back = version in history and (
            version != self.installed_version or version != self.latest_version
        )
        try:
            if version and put_back:
                await manager.async_rollback(
                    self.app, version, self.docker_data, self.installed_version
                )
            elif version and version != self.latest_version:
                raise HomeAssistantError(
                    f"version {version} can't be installed; available for rollback: "
                    f"{', '.join(history) or 'none'}"
                )
            elif self._update and self._update.has_update:
                await manager.async_update(self.app, self._update, self.docker_data)
            else:
                raise HomeAssistantError("no update available")
        except (AppError, DockerError) as err:
            if isinstance(err, UpdateKeptError):
                notify_update_kept(self.hass, self.app_key, err)

            raise HomeAssistantError(str(err)) from err
        finally:
            # also after a failure: the files may have changed (an update kept)
            await self.runtime.docker.async_refresh()
            await self.coordinator.async_check_now()

        # a note about an earlier update that failed is out of date now
        persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_{self.app_key}")
        refresh_disk(self.runtime)
