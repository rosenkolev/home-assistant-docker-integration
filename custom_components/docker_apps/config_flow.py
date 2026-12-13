"""Config flow: Docker connection, folders, options and store repositories."""

from __future__ import annotations

import posixpath
import re
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from ._docker_client import DockerClient, DockerError
from ._models import LABEL_WORKING_DIR
from ._store import KIND_CASAOS, KIND_RUNTIPI, KINDS, repo_id_for
from .apps import DEFAULT_UNTRACKED
from .catalog import CatalogError, Repository, async_fetch_repository, default_name
from .const import (
    CONF_APPS_ROOT,
    CONF_DATA_ROOT,
    CONF_DOCKER_URL,
    CONF_FILE_OWNER,
    CONF_READ_ONLY,
    CONF_REPO_KIND,
    CONF_REPO_URL,
    CONF_UNTRACKED,
    CONF_UPDATE_HOURS,
    DEFAULT_APPS_ROOT,
    DEFAULT_DATA_ROOT,
    DEFAULT_DOCKER_URL,
    DEFAULT_FILE_OWNER,
    DEFAULT_NAME,
    DEFAULT_UPDATE_HOURS,
    DOMAIN,
    KNOWN_REPOSITORIES,
    SUBENTRY_REPOSITORY,
    parse_owner,
)


def suggest_folders(containers: list[dict]) -> tuple[str, str]:
    """Guess the apps root and data root from the running compose projects."""
    dirs = sorted(
        {
            (c.get("Labels") or {}).get(LABEL_WORKING_DIR)
            for c in containers
            if (c.get("Labels") or {}).get(LABEL_WORKING_DIR)
        }
    )
    if not dirs:
        return DEFAULT_APPS_ROOT, DEFAULT_DATA_ROOT

    parents = {posixpath.dirname(d.rstrip("/")) for d in dirs}
    apps_root = parents.pop() if len(parents) == 1 else posixpath.commonpath(dirs)
    if apps_root in ("", "/"):
        return DEFAULT_APPS_ROOT, DEFAULT_DATA_ROOT

    sibling = posixpath.join(posixpath.dirname(apps_root), "volumes")
    sources = {
        m.get("Source", "")
        for c in containers
        for m in c.get("Mounts") or []
        if m.get("Type") == "bind"
    }
    data_root = (
        sibling
        if any(s.startswith(sibling + "/") for s in sources)
        else f"{apps_root.rstrip('/')}-data"
    )
    return apps_root, data_root


def detect_kind(url: str) -> str | None:
    lower = url.lower()
    if url in KNOWN_REPOSITORIES:
        return KNOWN_REPOSITORIES[url][0]

    if "tipi" in lower:
        return KIND_RUNTIPI

    if "casaos" in lower:
        return KIND_CASAOS

    return None


class DockerAppsConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> DockerAppsOptionsFlow:
        return DockerAppsOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_REPOSITORY: RepositorySubentryFlow}

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            client = DockerClient(user_input[CONF_DOCKER_URL])
            try:
                await client.async_connect()
                containers = await client.async_containers(all=True)
            except DockerError:
                errors["base"] = "cannot_connect"
            else:
                self._data = {CONF_DOCKER_URL: user_input[CONF_DOCKER_URL]}
                self._suggested = suggest_folders(containers)
                return await self.async_step_folders()
            finally:
                await client.async_close()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_DOCKER_URL, default=DEFAULT_DOCKER_URL): str}
            ),
            errors=errors,
        )

    async def async_step_folders(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title=DEFAULT_NAME,
                data={**self._data, **user_input},
            )

        apps_root, data_root = self._suggested
        return self.async_show_form(
            step_id="folders",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_APPS_ROOT, default=apps_root): str,
                    vol.Required(CONF_DATA_ROOT, default=data_root): str,
                    vol.Required(CONF_READ_ONLY, default=False): bool,
                }
            ),
        )


class DockerAppsOptionsFlow(OptionsFlow):
    """Options; the entry update listener reloads when they change."""

    async def async_step_init(self, user_input: dict | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        current = {**entry.data, **entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input[CONF_UNTRACKED] = [
                part.strip().lower()
                for part in user_input.get(CONF_UNTRACKED, "").split(",")
                if part.strip()
            ]
            user_input[CONF_FILE_OWNER] = user_input.get(CONF_FILE_OWNER, "").strip()
            try:
                parse_owner(user_input[CONF_FILE_OWNER])
            except ValueError:
                errors[CONF_FILE_OWNER] = "invalid_owner"

            if not errors:
                return self.async_create_entry(data=user_input)

            current = {**current, **user_input}

        untracked = current.get(CONF_UNTRACKED)
        if untracked is None:
            untracked = list(DEFAULT_UNTRACKED)

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_UNTRACKED, default=", ".join(untracked)): str,
                    vol.Required(
                        CONF_APPS_ROOT,
                        default=current.get(CONF_APPS_ROOT, DEFAULT_APPS_ROOT),
                    ): str,
                    vol.Required(
                        CONF_DATA_ROOT,
                        default=current.get(CONF_DATA_ROOT, DEFAULT_DATA_ROOT),
                    ): str,
                    vol.Optional(
                        CONF_FILE_OWNER,
                        default=current.get(CONF_FILE_OWNER, DEFAULT_FILE_OWNER),
                    ): str,
                    vol.Required(
                        CONF_READ_ONLY, default=current.get(CONF_READ_ONLY, False)
                    ): bool,
                    vol.Required(
                        CONF_UPDATE_HOURS,
                        default=current.get(CONF_UPDATE_HOURS, DEFAULT_UPDATE_HOURS),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1,
                            max=168,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="h",
                        )
                    ),
                }
            ),
            errors=errors,
        )


class RepositorySubentryFlow(ConfigSubentryFlow):
    """Add an app store."""

    _error = ""

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> SubentryFlowResult:
        errors = {}
        if user_input is not None:
            url = user_input[CONF_REPO_URL].strip().rstrip("/")
            kind = user_input.get(CONF_REPO_KIND) or detect_kind(url)
            entry = self._get_entry()
            if any(s.data.get(CONF_REPO_URL) == url for s in entry.subentries.values()):
                return self.async_abort(reason="already_configured")

            if kind not in KINDS:
                errors[CONF_REPO_KIND] = "unknown_kind"
            else:
                if url in KNOWN_REPOSITORIES:
                    name = KNOWN_REPOSITORIES[url][1]
                else:
                    name = default_name(url)

                repository = Repository(url=url, kind=kind, name=name)
                try:
                    apps, _, info = await async_fetch_repository(
                        async_get_clientsession(self.hass), self.hass, repository
                    )
                except (CatalogError, OSError, TimeoutError, ValueError) as err:
                    errors["base"] = "cannot_fetch"
                    self._error = str(err)
                else:
                    if not apps:
                        errors["base"] = "no_apps"
                    else:
                        # the name the store gives itself (CasaOS store-config.json)
                        if info:
                            name = info.text("name", self.hass.config.language)

                        return self.async_create_entry(
                            title=f"{name} ({len(apps)} apps)",
                            data={
                                CONF_REPO_URL: url,
                                CONF_REPO_KIND: kind,
                                "name": name,
                            },
                            unique_id=url,
                        )

        added = {
            s.data.get(CONF_REPO_URL) for s in self._get_entry().subentries.values()
        }
        options = [
            SelectOptionDict(value=url, label=f"{label} – {url}")
            for url, (_, label) in KNOWN_REPOSITORIES.items()
            if url not in added
        ]
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_REPO_URL): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(CONF_REPO_KIND): SelectSelector(
                        SelectSelectorConfig(
                            options=list(KINDS), translation_key="repository_kind"
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"error": self._error},
        )

    async def async_step_reconfigure(
        self, user_input: dict | None = None
    ) -> SubentryFlowResult:
        """Download the repositories again, now; repositories that didn't change
        are skipped, so this stays quick. A new address (the repository moved or
        was renamed) keeps the apps installed from it as its apps."""
        entry = self._get_entry()
        subentry = self._get_reconfigure_subentry()
        url = subentry.data[CONF_REPO_URL]
        errors = {}
        if user_input is not None:
            if entry.state is not ConfigEntryState.LOADED:
                return self.async_abort(reason="not_loaded")

            runtime = entry.runtime_data
            new_url = (user_input.get(CONF_REPO_URL) or url).strip().rstrip("/")
            if new_url != url:
                return await self._async_move(entry, subentry, url, new_url)

            await runtime.catalog.async_refresh()
            # store app updates show up after the check, without holding the form
            self.hass.async_create_task(runtime.updates.async_check_now())
            repo_id = repo_id_for(url)
            count = sum(
                1 for a in runtime.catalog.apps.values() if a.repo_id == repo_id
            )
            if error := runtime.catalog.errors.get(repo_id):
                errors["base"] = "cannot_fetch"
                self._error = error
            elif not count:
                errors["base"] = "no_apps"
            else:
                return self.async_update_and_abort(
                    entry, subentry, title=count_in_title(subentry.title, count)
                )

        return self._reconfigure_form(url, errors)

    def _reconfigure_form(self, url: str, errors: dict) -> SubentryFlowResult:
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema({vol.Optional(CONF_REPO_URL, default=url): str}),
            errors=errors,
            description_placeholders={"url": url, "error": self._error},
        )

    async def _async_move(self, entry, subentry, url: str, new_url: str):
        """The repository is at a new address: download it from there, then the
        installed apps of the old address become apps of the new one."""
        if any(
            s.data.get(CONF_REPO_URL) == new_url
            for s in entry.subentries.values()
            if s.subentry_id != subentry.subentry_id
        ):
            return self.async_abort(reason="already_configured")

        kind = subentry.data[CONF_REPO_KIND]
        old_name = subentry.data.get("name") or ""
        name = KNOWN_REPOSITORIES.get(new_url, (None, default_name(new_url)))[1]
        try:
            apps, _, info = await async_fetch_repository(
                async_get_clientsession(self.hass),
                self.hass,
                Repository(url=new_url, kind=kind, name=name),
            )
        except (CatalogError, OSError, TimeoutError, ValueError) as err:
            self._error = str(err)
            return self._reconfigure_form(new_url, {"base": "cannot_fetch"})

        if not apps:
            return self._reconfigure_form(new_url, {"base": "no_apps"})

        # the name the store gives itself, as when it is added
        if info:
            name = info.text("name", self.hass.config.language)

        # a title the user renamed keeps its name
        title = count_in_title(subentry.title, len(apps))
        if re.fullmatch(rf"{re.escape(old_name)} \(\d+ apps\)", subentry.title):
            title = f"{name} ({len(apps)} apps)"

        await entry.runtime_data.manager.async_move_repository(
            repo_id_for(url), repo_id_for(new_url)
        )
        # the update listener loads the catalog of the new address
        return self.async_update_and_abort(
            entry,
            subentry,
            unique_id=new_url,
            title=title,
            data={**subentry.data, CONF_REPO_URL: new_url, "name": name},
        )


def count_in_title(title: str, count: int) -> str:
    """The title with the new number of apps; a title the user renamed keeps its name."""
    return re.sub(r"\(\d+ apps\)$", f"({count} apps)", title)
