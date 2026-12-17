"""Actions: logs on demand, manage, recreate, container control, prune, store."""

# cspell:words coro

from __future__ import annotations

import asyncio

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from ._compose import ComposeError
from ._docker_client import DockerError
from ._models import AppInfo, ContainerInfo
from .apps import AppError, JobError, UpdateKeptError, notify_update_kept
from .catalog import CatalogError
from .const import _LOGGER, DOMAIN, EVENT_DOCKER
from .coordinator import DockerAppsConfigEntry, DockerAppsRuntime
from .entity import async_remove_stale_devices

ATTR_APP = "app"
ATTR_CONTAINER = "container"
MAX_TAIL = 5000

# prune kind -> (Docker resource, filters)
# in the order they run: volumes before containers, so the volumes of stopped
# containers removed in the same clean-up stay
PRUNE = {
    # one by one, so volumes of installed apps without containers stay
    "volumes": ("volumes", None),
    # stopped apps (compose projects) stay; containers_apps removes them too
    "containers": ("containers", {"label!": ["com.docker.compose.project"]}),
    "containers_apps": ("containers", None),
    "images": ("images", {"dangling": ["true"]}),
    "images_unused": ("images", {"dangling": ["false"]}),
    "networks": ("networks", None),
    "build_cache": ("build", None),
}


def tag_filter(value) -> str:
    """A tag filter: kept as text, refused when it isn't a valid regular expression."""
    value = cv.string(value)
    cv.is_regex(value)
    return value


def get_runtime(hass: HomeAssistant) -> tuple[DockerAppsConfigEntry, DockerAppsRuntime]:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError("Docker Apps is not loaded")

    return entries[0], entries[0].runtime_data


def get_app(runtime: DockerAppsRuntime, app_key: str) -> AppInfo:
    if app := runtime.docker.data.apps.get(app_key):
        return app

    raise ServiceValidationError(f"app '{app_key}' not found")


def get_container(runtime: DockerAppsRuntime, key: str) -> ContainerInfo:
    containers = runtime.docker.data.containers
    if key in containers:
        return containers[key]

    for container in containers.values():
        if key in (container.name, container.short_id, container.id):
            return container

    raise ServiceValidationError(f"container '{key}' not found")


def refresh_disk(runtime: DockerAppsRuntime) -> None:
    """Disk usage (checked hourly) after images or apps came or went; in the
    background, as Docker takes a while to count it."""
    disk = runtime.disk
    disk.config_entry.async_create_background_task(
        disk.hass, disk.async_refresh(), f"{DOMAIN} disk usage"
    )


async def _call(coro):
    try:
        return await coro
    except (AppError, ComposeError, DockerError, CatalogError) as err:
        raise HomeAssistantError(str(err)) from err


async def _call_update(hass: HomeAssistant, app: AppInfo, coro):
    """As _call, for work that can leave a half done update behind: the user is
    told that it was kept."""
    try:
        return await coro
    except UpdateKeptError as err:
        notify_update_kept(hass, app.key, err)
        raise HomeAssistantError(str(err)) from err
    except (AppError, ComposeError, DockerError) as err:
        raise HomeAssistantError(str(err)) from err


@callback
def async_register_services(hass: HomeAssistant) -> None:
    prune_lock = asyncio.Lock()

    def writable_runtime() -> DockerAppsRuntime:
        return writable()[1]

    def writable() -> tuple[DockerAppsConfigEntry, DockerAppsRuntime]:
        entry, runtime = get_runtime(hass)
        if runtime.read_only:
            raise ServiceValidationError("Docker Apps is in read-only mode")

        return entry, runtime

    async def logs(call: ServiceCall) -> ServiceResponse:
        _, runtime = get_runtime(hass)
        if key := call.data.get(ATTR_CONTAINER):
            containers = [get_container(runtime, key)]
        elif app_key := call.data.get(ATTR_APP):
            containers = runtime.docker.data.app_containers(
                get_app(runtime, app_key).key
            )
        else:
            raise ServiceValidationError("give an app or a container")

        return {
            "logs": {
                c.key: await _call(
                    runtime.client.async_container_logs(
                        c.id,
                        tail=call.data["tail"],
                        since=call.data.get("since"),
                        timestamps=True,
                        tty=c.tty,
                    )
                )
                for c in containers
            }
        }

    async def manage(call: ServiceCall) -> None:
        _, runtime = get_runtime(hass)
        changes = dict(call.data)
        app = get_app(runtime, changes.pop(ATTR_APP))
        shown = changes.pop("allowed_access", None)
        if changes.pop("allow_host_access", False):
            update = (runtime.updates.data or {}).get(app.key)
            if not update or not update.store_app:
                raise ServiceValidationError(f"{app.key} has no app store update")

            await _call(
                runtime.manager.async_allow_access(app.key, update.store_app, shown)
            )

        if changes:
            await runtime.manager.async_configure(app.key, **changes)

        await runtime.updates.async_check_now()

    async def update_services(call: ServiceCall) -> ServiceResponse:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        changes = await _call_update(
            hass,
            app,
            runtime.manager.async_update_services(
                app, call.data["services"], call.data.get("tag"), runtime.docker.data
            ),
        )
        await runtime.docker.async_refresh()
        await runtime.updates.async_check_now()
        return {"updated": changes}

    async def skip_update(call: ServiceCall) -> None:
        _, runtime = get_runtime(hass)
        app = get_app(runtime, call.data[ATTR_APP])
        update = (runtime.updates.data or {}).get(app.key)
        if update and update.store_app is not None:
            # its services change with the package; skip the update entity instead
            raise ServiceValidationError(
                f"{app.key} is updated as one package from its store"
            )

        versions = {
            s.service: s.latest
            for s in (update.services if update else [])
            if s.service in call.data["services"] and s.has_update
        }
        if not versions:
            raise ServiceValidationError("these services have no update to skip")

        await runtime.manager.async_skip(app.key, versions)
        await runtime.updates.async_check_now()

    async def recreate(call: ServiceCall) -> None:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        await _call(
            runtime.manager.async_recreate(app, runtime.docker.data, call.data["pull"])
        )
        await runtime.docker.async_refresh()

    async def container_action(call: ServiceCall) -> None:
        runtime = writable_runtime()
        container = get_container(runtime, call.data[ATTR_CONTAINER])
        action = call.service.removeprefix("container_")
        if action == "stop" and container.id == runtime.manager.self_container_id:
            raise ServiceValidationError("Home Assistant can't stop itself")

        try:
            runtime.manager.check_alone(container.app_key)
        except AppError as err:
            raise HomeAssistantError(str(err)) from err

        await _call(runtime.client.async_container_action(container.id, action))
        await runtime.docker.async_refresh()

    async def prune(call: ServiceCall) -> ServiceResponse:
        entry, runtime = writable()
        kinds = [k for k in PRUNE if k in call.data["kind"]]
        total = {"space_reclaimed": 0, "removed": 0}
        # all kinds in one call: a closed or refreshed browser doesn't stop the rest
        runtime.pruning += 1
        try:
            for index, kind in enumerate(kinds):
                # Docker refuses a second prune while one runs: they wait for each other
                async with prune_lock:
                    try:
                        result = await _async_prune(runtime, kind)
                    except HomeAssistantError as err:
                        if index == 0 or not call.return_response:
                            raise

                        # what was removed before stays removed: say so, and what failed
                        _LOGGER.warning("Clean-up of %s failed: %s", kind, err)
                        return {**total, "error": str(err)}

                total["space_reclaimed"] += result["space_reclaimed"]
                total["removed"] += result["removed"]
                if kind == "containers_apps":
                    async_remove_stale_devices(hass, entry)
        finally:
            runtime.pruning -= 1

        return total

    async def _async_prune(runtime: DockerAppsRuntime, kind: str) -> ServiceResponse:
        resource, filters = PRUNE[kind]
        if resource == "volumes":
            result = await _call(
                runtime.manager.async_prune_volumes(runtime.docker.data)
            )
            await runtime.disk.async_refresh()
            return result

        # ImagesDeleted lists every layer too, so images are counted before and after
        if resource == "images":
            before = len(await _call(runtime.client.async_images()))

        result = await _call(runtime.client.async_prune(resource, filters))
        await runtime.disk.async_refresh()
        await runtime.docker.async_refresh()
        if resource == "images":
            removed = before - len(await _call(runtime.client.async_images()))
        else:
            removed = sum(
                len(v) for k, v in result.items() if k.endswith("Deleted") and v
            )

        return {"space_reclaimed": result.get("SpaceReclaimed", 0), "removed": removed}

    async def set_environment(call: ServiceCall) -> None:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        await _call(
            runtime.manager.async_set_environment(
                app,
                call.data["service"],
                call.data["variables"],
                runtime.docker.data,
                call.data["remove"],
            )
        )
        await runtime.docker.async_refresh()

    async def set_volumes(call: ServiceCall) -> None:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        await _call(
            runtime.manager.async_set_volumes(
                app, call.data["service"], call.data["volumes"], runtime.docker.data
            )
        )
        await runtime.docker.async_refresh()

    async def set_services(call: ServiceCall) -> None:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        await _call(
            runtime.manager.async_set_services(
                app,
                call.data["services"],
                runtime.docker.data,
                call.data.get("values"),
            )
        )
        await runtime.docker.async_refresh()

    async def set_variant(call: ServiceCall) -> None:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        await _call_update(
            hass,
            app,
            runtime.manager.async_set_variant(
                app, call.data["variant"], runtime.docker.data
            ),
        )
        await runtime.docker.async_refresh()
        await runtime.updates.async_check_now()

    async def run_job(call: ServiceCall) -> ServiceResponse:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        service = call.data["service"]
        try:
            result = await runtime.manager.async_run_job(
                app.key,
                service,
                runtime.docker.data,
                call.data.get("timeout") or None,
            )
        except (AppError, ComposeError, DockerError) as err:
            # for automations on any job: the job's own fails with the error
            hass.bus.async_fire(
                EVENT_DOCKER,
                {
                    "app": app.key,
                    "service": service,
                    "type": "job",
                    "action": "failed",
                    "error": str(err),
                    "exit_code": (
                        err.result.get("exit_code")
                        if isinstance(err, JobError)
                        else None
                    ),
                },
            )
            raise HomeAssistantError(str(err)) from err
        finally:
            await runtime.docker.async_refresh()

        return result

    async def schedule_job(call: ServiceCall) -> None:
        runtime = writable_runtime()
        app = get_app(runtime, call.data[ATTR_APP])
        await runtime.schedules.async_create(
            app.key, call.data["service"], runtime.docker.data
        )

    async def check_updates(call: ServiceCall) -> None:
        _, runtime = get_runtime(hass)
        await runtime.updates.async_check_now(refresh_catalog=call.data["repositories"])

    async def install(call: ServiceCall) -> ServiceResponse:
        runtime = writable_runtime()
        try:
            store_app = runtime.catalog.get(call.data["store_app"])
        except CatalogError as err:
            raise ServiceValidationError(str(err)) from err

        arch = runtime.docker.data.host.arch
        if not store_app.supports(arch):
            raise ServiceValidationError(f"{store_app.name} doesn't support {arch}")

        notification_id = f"{DOMAIN}_install_{store_app.app_id}"
        try:
            key = await _call(
                runtime.manager.async_install_store_app(
                    store_app,
                    app_key=call.data.get("name"),
                    values=call.data.get("values"),
                    data=runtime.docker.data,
                    use_existing_data=call.data["use_existing_data"],
                    allow_host_access=call.data["allow_host_access"],
                    allowed_access=call.data.get("allowed_access"),
                    services=call.data.get("services"),
                    variant=call.data.get("variant"),
                    schedules=call.data.get("schedules"),
                    ignore_requirements=call.data["ignore_requirements"],
                )
            )
        except HomeAssistantError as err:
            # also shown after the page was closed or refreshed during the install
            persistent_notification.async_create(
                hass,
                f"{store_app.name} wasn't installed: {err}",
                title="Docker Apps",
                notification_id=notification_id,
            )
            raise

        persistent_notification.async_dismiss(hass, notification_id)
        await runtime.docker.async_refresh()
        # the definitions of the new app, then the schedules the user wants
        await runtime.manager.async_refresh_definitions(runtime.docker.data)
        await runtime.schedules.async_sync(runtime.docker.data)
        await runtime.updates.async_check_now()
        refresh_disk(runtime)
        return {"app": key}

    async def uninstall(call: ServiceCall) -> None:
        entry, runtime = writable()
        app = get_app(runtime, call.data[ATTR_APP])
        jobs = list(runtime.manager.jobs_of(app.key))
        await _call(
            runtime.manager.async_uninstall(
                app, runtime.docker.data, call.data["remove_data"]
            )
        )
        await runtime.schedules.async_remove(app.key, jobs)
        await runtime.docker.async_refresh()
        async_remove_stale_devices(hass, entry)
        refresh_disk(runtime)

    # admin only too: logs can hold secrets
    async_register_admin_service(
        hass,
        DOMAIN,
        "logs",
        logs,
        schema=vol.Schema(
            {
                vol.Optional(ATTR_APP): cv.string,
                vol.Optional(ATTR_CONTAINER): cv.string,
                vol.Optional("tail", default=100): vol.All(
                    vol.Coerce(int), vol.Range(1, MAX_TAIL)
                ),
                vol.Optional("since"): vol.Coerce(int),
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    admin_services = {
        "manage": (
            manage,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Optional("managed"): cv.boolean,
                vol.Optional("launcher"): cv.boolean,
                vol.Optional("services"): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("include"): tag_filter,
                vol.Optional("exclude"): tag_filter,
                vol.Optional("upstream"): cv.string,
                vol.Optional("allow_db_minor"): cv.boolean,
                vol.Optional("allow_host_access"): cv.boolean,
                vol.Optional("allowed_access"): vol.All(cv.ensure_list, [cv.string]),
            },
        ),
        "update_services": (
            update_services,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("services"): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("tag"): cv.string,
            },
        ),
        "skip_update": (
            skip_update,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("services"): vol.All(cv.ensure_list, [cv.string]),
            },
        ),
        "recreate": (
            recreate,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Optional("pull", default=False): cv.boolean,
            },
        ),
        "container_start": (
            container_action,
            {vol.Required(ATTR_CONTAINER): cv.string},
        ),
        "container_stop": (container_action, {vol.Required(ATTR_CONTAINER): cv.string}),
        "container_restart": (
            container_action,
            {vol.Required(ATTR_CONTAINER): cv.string},
        ),
        "set_environment": (
            set_environment,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("service"): cv.string,
                vol.Optional("variables", default={}): {cv.string: cv.string},
                vol.Optional("remove", default=[]): [cv.string],
            },
        ),
        "set_volumes": (
            set_volumes,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("service"): cv.string,
                vol.Required("volumes"): [
                    vol.Schema(
                        {
                            vol.Optional("source"): vol.Any(None, cv.string),
                            vol.Required("target"): cv.string,
                            vol.Optional("read_only", default=False): cv.boolean,
                        }
                    )
                ],
            },
        ),
        "set_services": (
            set_services,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("services"): {cv.string: cv.boolean},
                vol.Optional("values"): {cv.string: cv.string},
            },
        ),
        "set_variant": (
            set_variant,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("variant"): cv.string,
            },
        ),
        "run_job": (
            run_job,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("service"): cv.string,
                vol.Optional("timeout"): vol.All(vol.Coerce(int), vol.Range(0, 86400)),
            },
        ),
        "schedule_job": (
            schedule_job,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Required("service"): cv.string,
            },
        ),
        "prune": (
            prune,
            {
                vol.Required("kind"): vol.All(
                    cv.ensure_list, vol.Length(min=1), [vol.In(list(PRUNE))]
                )
            },
        ),
        "check_updates": (
            check_updates,
            {vol.Optional("repositories", default=False): cv.boolean},
        ),
        "install": (
            install,
            {
                vol.Required("store_app"): cv.string,
                vol.Optional("name"): cv.string,
                vol.Optional("values"): {cv.string: cv.string},
                vol.Optional("use_existing_data", default=False): cv.boolean,
                vol.Optional("allow_host_access", default=False): cv.boolean,
                vol.Optional("allowed_access"): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("services"): {cv.string: cv.boolean},
                vol.Optional("variant"): cv.string,
                vol.Optional("schedules"): vol.All(cv.ensure_list, [cv.string]),
                vol.Optional("ignore_requirements", default=False): cv.boolean,
            },
        ),
        "uninstall": (
            uninstall,
            {
                vol.Required(ATTR_APP): cv.string,
                vol.Optional("remove_data", default=False): cv.boolean,
            },
        ),
    }
    with_response = {"update_services", "prune", "install", "run_job"}
    for name, (handler, schema) in admin_services.items():
        async_register_admin_service(
            hass,
            DOMAIN,
            name,
            handler,
            vol.Schema(schema),
            supports_response=(
                SupportsResponse.OPTIONAL
                if name in with_response
                else SupportsResponse.NONE
            ),
        )
