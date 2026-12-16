"""Websocket API for the Docker Apps panel (read-only views and live logs)."""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ._compose import ComposeError
from ._definition import AppDefinition, JobDefinition, parse_definition
from ._docker_client import DockerError
from ._models import LABEL_PROJECT, split_image
from ._store import StoreApp, service_notes
from ._variants import choose_variant
from ._yaml import safe_load
from .apps import AppError, mqtt_values
from .catalog import CatalogError
from .const import DOMAIN
from .entity import app_identifier, app_web, connected_devices, device_tree
from .schedules import automation_id
from .services import MAX_TAIL, get_container, get_runtime


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    for command in (
        ws_state,
        ws_store,
        ws_store_app,
        ws_store_ports,
        ws_requirements,
        ws_app_about,
        ws_app_action,
        ws_app_services,
        ws_app_variants,
        ws_app_environment,
        ws_app_volumes,
        ws_resources,
        ws_logs_subscribe,
    ):
        websocket_api.async_register_command(hass, command)


def repository_name(
    runtime, store: dict | None, language: str | None = None
) -> str | None:
    """Name of the repository a store app came from; None once it is removed."""
    if not store:
        return None

    return runtime.catalog.name(store.get("repo_id"), language)


def repository_removed(runtime, store: dict | None) -> bool:
    """A store app whose repository is removed since: the panel says so."""
    return bool(store) and not runtime.catalog.name(store.get("repo_id"))


def installed_from(runtime, store: dict | None) -> StoreApp | None:
    """The store app an installed app came from, while its repository lists it."""
    if not store:
        return None

    apps = runtime.catalog.apps
    return apps.get(f"{store.get('repo_id')}.{store.get('app_id')}") or next(
        (
            a
            for a in apps.values()
            if a.repo_id == store.get("repo_id") and a.name == store.get("name")
        ),
        None,
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/state", vol.Optional("language"): str}
)
@websocket_api.require_admin
@callback
def ws_state(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    entry, runtime = get_runtime(hass)
    data = runtime.docker.data
    stats = runtime.stats.data or {}
    updates = runtime.updates.data or {}
    manager = runtime.manager
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    children = connected_devices(devices)
    required_by = manager.required_by(data)
    language = msg.get("language")

    apps = []
    for app in sorted(data.apps.values(), key=lambda a: a.key):
        settings = manager.get(app.key)
        update = updates.get(app.key)
        device = devices.async_get_device_by_identifier(
            app_identifier(entry.entry_id, app.key), entry.entry_id
        )
        tracking = manager.service_images(app.key, data)
        definition = manager.definitions.get(app.key, AppDefinition())
        # the devices to list the app's entities of: its own when it declares
        # entities (x-docker-apps), with the ones connected via it (MQTT); none
        # for an app with only the entities every app has
        tree = device_tree(children, device.id) if device else []
        entity_devices = tree if len(tree) > 1 or definition.entities else []
        service_updates = {s.service: s for s in update.services} if update else {}
        containers = []
        for c in data.app_containers(app.key):
            s = stats.get(c.key)
            su = service_updates.get(c.service)
            containers.append(
                {
                    "key": c.key,
                    "name": c.name,
                    "service": c.service,
                    "image": c.image,
                    "state": c.state,
                    "health": c.health,
                    "started": c.started_at.isoformat() if c.started_at else None,
                    "restarts": c.restart_count,
                    "exit_code": c.exit_code,
                    "finished": c.finished_at.isoformat() if c.finished_at else None,
                    # why it stopped: Docker's error, else its last log line
                    "reason": c.error or c.last_log,
                    "cpu": s.cpu_percent if s else None,
                    "memory": s.memory_usage if s else None,
                    "tracked": tracking[c.service or c.name][1],
                    "latest": su.latest if su and su.has_update else None,
                    "required": bool(su and su.required),
                    # the store's version, when the user's override pins another
                    "held": su.held if su else None,
                    # a newer tag upstream that the store hasn't adopted yet
                    "upstream": update.upstream.get(c.service) if update else None,
                    "is_self": c.id == manager.self_container_id,
                }
            )

        apps.append(
            {
                "key": app.key,
                "name": manager.display_name(app),
                "icon": manager.display_icon(app.key),
                # an app you wrote that says what it is (x-docker-apps title)
                "described": bool(manager.own_info(app.key)),
                "compose": app.is_compose,
                "editable": manager.can_edit(app),
                "configurable": manager.can_edit(app)
                and manager.override_path(app) is not None,
                "managed": settings.managed,
                "launcher": manager.in_launcher(
                    app.key, app_web(runtime, app) is not None
                ),
                "version": manager.display_version(app, data),
                "store": bool(settings.store),
                # the repository the app was installed from
                "source": repository_name(runtime, settings.store, language),
                "source_removed": repository_removed(runtime, settings.store),
                "required_by": required_by.get(app.key, []),
                "entity_devices": entity_devices,
                "entities": sum(
                    len(er.async_entries_for_device(entities, d))
                    for d in entity_devices
                ),
                "include": settings.include,
                "exclude": settings.exclude,
                "upstream": settings.upstream,
                "allow_db_minor": settings.allow_db_minor,
                "busy": manager.busy_label(app.key),
                "progress": manager.progress.get(app.key),
                "web": app_web(runtime, app),
                "device_id": device.id if device else None,
                "update": (
                    {
                        "installed": update.installed_version,
                        "latest": update.latest_version,
                        "available": update.has_update,
                        "error": update.error,
                        "blocked": update.blocked,
                        "new_access": update.new_access,
                        "store": bool(update.store_app),
                        # the store's own text in the user's language, else
                        # the notes read from its release_url
                        "release_notes": (
                            update.store_app.text("release_notes", language)
                            if update.store_app
                            else None
                        )
                        or update.release_notes,
                        # where to read more when the store has no notes
                        "homepage": (
                            update.store_app.website or update.store_app.source
                            if update.store_app
                            else None
                        ),
                        "changes": [
                            {
                                "service": s.service,
                                "image": split_image(s.image)[0],
                                "current": s.current,
                                "latest": s.latest,
                                "required": s.required,
                                "held": s.held,
                            }
                            for s in update.targets
                        ],
                        "kept": [
                            {
                                "service": s.service,
                                "image": s.image,
                                "latest": s.latest if s.has_update else None,
                                "held": s.held,
                            }
                            # untracked ones, and the user's pinned images
                            for s in update.services
                            if s in update.kept or (s.held and not s.has_update)
                        ],
                    }
                    if update
                    else None
                ),
                "history": manager.history_versions(app.key),
                "containers": containers,
                # running apps that an update stops meanwhile
                "dependents": manager.dependents(app.key, data),
                "variants": [v.name for v in definition.variants],
                "jobs": job_states(hass, runtime, app, definition),
            }
        )

    host = data.host
    connection.send_result(
        msg["id"],
        {
            "host": {
                "name": host.name,
                "version": host.version,
                "arch": host.arch,
                "containers": host.containers,
                "running": host.containers_running,
            },
            "disk": asdict(runtime.disk.data) if runtime.disk.data else None,
            # the browser clock can differ from the Docker host; uptime uses this
            "now": dt_util.utcnow().isoformat(),
            "read_only": runtime.read_only,
            "mounted": manager.paths.as_list(),
            "apps_root": manager.apps_root,
            "data_root": manager.data_root,
            "apps": apps,
        },
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/store", vol.Optional("language"): str}
)
@websocket_api.require_admin
@callback
def ws_store(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    _, runtime = get_runtime(hass)
    catalog = runtime.catalog
    data = runtime.docker.data
    arch = data.host.arch
    installing = {store_id: key for key, store_id in runtime.manager.installing.items()}
    # the names and taglines in the user's language, where the store has it
    language = msg.get("language")
    names = {a.id: a.text("name", language) for a in catalog.apps.values()}
    connection.send_result(
        msg["id"],
        {
            "repositories": [
                {
                    "id": r.id,
                    "name": catalog.name(r.id, language),
                    "error": catalog.errors.get(r.id),
                }
                for r in catalog.repositories.values()
            ],
            "apps": [
                {
                    "id": a.id,
                    "repo_id": a.repo_id,
                    "app_id": a.app_id,
                    "name": names[a.id],
                    "tagline": a.text("tagline", language),
                    "icon": a.icon,
                    "categories": a.categories,
                    "version": a.version,
                    # no web UI: runs in the background (a broker, a database)
                    "background": not a.web_port,
                    "supported": a.supports(arch),
                    # one copy per app, from any repository
                    "installed": runtime.manager.installed_as(a, data),
                    "installing": installing.get(a.id),
                }
                for a in sorted(
                    catalog.apps.values(), key=lambda a: names[a.id].lower()
                )
            ],
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/store/app",
        vol.Required("app_id"): str,
        vol.Optional("language"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_store_app(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    _, runtime = get_runtime(hass)
    try:
        app = runtime.catalog.get(msg["app_id"])
    except CatalogError as err:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, str(err))
        return

    detail = app.as_dict(with_compose=False)
    detail.pop("translations")
    # the texts in the user's language, where the store has it; the folder name
    # comes from the English name (Latin letters)
    detail["name_en"] = app.name
    # the store it comes from, as in About
    repository = runtime.catalog.repositories.get(app.repo_id)
    detail["repository"] = runtime.catalog.name(app.repo_id, msg.get("language"))
    detail["repository_url"] = repository_page(repository.url) if repository else None
    detail.update(app.localized(msg.get("language")))
    # parsing YAML takes a while: not in the loop
    detail["services"], definition = await hass.async_add_executor_job(
        lambda: (
            service_notes(app.compose, msg.get("language")),
            parse_definition(safe_load(app.compose)),
        )
    )
    detail.update(definition_info(hass, runtime, definition))
    detail["ports"] = await runtime.manager.async_check_ports(app, runtime.docker.data)
    if definition.variants:
        try:
            hardware = await runtime.manager.async_hardware()
        except (AppError, DockerError):
            hardware = set()

        chosen = choose_variant(definition.variants, hardware)
        detail["variant"] = chosen.name if chosen else None

    connection.send_result(msg["id"], detail)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/store/ports",
        vol.Required("app_id"): str,
        vol.Optional("web_port"): vol.All(vol.Coerce(int), vol.Range(1, 65535)),
        vol.Optional("name"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_store_ports(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Check the ports and name of a store app again, for another web port or name."""
    _, runtime = get_runtime(hass)
    try:
        app = runtime.catalog.get(msg["app_id"])
    except CatalogError as err:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, str(err))
        return

    connection.send_result(
        msg["id"],
        await runtime.manager.async_check_ports(
            app, runtime.docker.data, msg.get("web_port"), msg.get("name")
        ),
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/app/about",
        vol.Required("app"): str,
        vol.Optional("language"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_app_about(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """An installed app, shown like the install dialog shows a store app: what the
    store says about it, its services, what it requires, its entities, the ports
    it publishes and the host access the user allowed."""
    _, runtime = get_runtime(hass)
    app = runtime.docker.data.apps.get(msg["app"])
    if app is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "app not found")
        return

    store = runtime.manager.get(app.key).store or {}
    listed = installed_from(runtime, store)
    repository = runtime.catalog.repositories.get(store.get("repo_id"))
    language = msg.get("language")
    try:
        services = await runtime.manager.async_services(app, language)
    except (AppError, ComposeError, OSError):
        services = []  # files that can't be read: the rest is still worth showing

    definition = runtime.manager.definitions.get(app.key) or AppDefinition()
    # an app you wrote: what its x-docker-apps says about it
    own = {} if store else runtime.manager.own_info(app.key, language)
    ports = sorted(
        {
            int(host)
            for c in runtime.docker.data.app_containers(app.key)
            for mapping in c.ports
            if (host := mapping.split(":", 1)[0]).isdigit()
        }
    )
    connection.send_result(
        msg["id"],
        {
            **definition_info(hass, runtime, definition, app.key),
            "services": services,
            "ports": ports,
            "access": store.get("access") or [],
            "listed": listed is not None or bool(own),
            "tagline": listed.text("tagline", language)
            if listed
            else own.get("tagline", ""),
            "description": listed.text("description", language)
            if listed
            else own.get("description", ""),
            "tips": listed.text("tips", language) if listed else "",
            "categories": listed.categories if listed else own.get("categories", []),
            "author": listed.author if listed else "",
            "website": listed.website if listed else own.get("website"),
            "project": listed.source if listed else None,
            "repository": repository_name(runtime, store, language),
            "repository_removed": repository_removed(runtime, store),
            "repository_url": repository_page(repository.url) if repository else None,
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/requirements",
        vol.Exclusive("app", "which"): str,
        vol.Exclusive("app_id", "which"): str,
        vol.Optional("name"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_requirements(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """What an installed app (`app`) or a store app (`app_id`, to install as `name`)
    requires, and whether it is there: ports and devices are looked at now."""
    _, runtime = get_runtime(hass)
    manager = runtime.manager
    app_key = msg.get("app")
    if app_key:
        definition = manager.definitions.get(app_key) or AppDefinition()
    else:
        try:
            store_app = runtime.catalog.get(msg.get("app_id", ""))
        except CatalogError as err:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, str(err))
            return

    try:
        if not app_key:
            definition = await manager.async_definition_to_install(
                store_app, msg.get("name") or store_app.name
            )

        states = await manager.async_requirement_states(
            definition, runtime.docker.data, app_key
        )
    except (AppError, ComposeError, DockerError, OSError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    connection.send_result(msg["id"], states)


def job_info(service: str, job: JobDefinition) -> dict:
    return {
        "service": service,
        "schedule": asdict(job.schedule) if job.schedule else None,
    }


def job_states(hass: HomeAssistant, runtime, app, definition: AppDefinition) -> list:
    """Each job of an app: its schedule as the app sets it, its automation (made
    by the user's choice; its traces are the runs), and its last run as Docker
    knows it (the job's container)."""
    manager = runtime.manager
    containers = {c.service: c for c in runtime.docker.data.app_containers(app.key)}
    result = []
    for service, job in definition.jobs.items():
        entity_id = runtime.schedules.entity_id(app.key, service)
        state = hass.states.get(entity_id) if entity_id else None
        last = containers.get(service)
        result.append(
            {
                **job_info(service, job),
                "running": (app.key, service) in manager.running_jobs
                or bool(last and last.running),
                "automation": entity_id,
                "automation_id": automation_id(app.key, service),
                "automation_on": state.state == "on" if state else None,
                "last": {
                    "exit_code": last.exit_code,
                    "started": last.started_at.isoformat() if last.started_at else None,
                    "finished": last.finished_at.isoformat()
                    if last.finished_at
                    else None,
                    "reason": last.error or last.last_log,
                }
                if last and last.finished_at and not last.running
                else None,
            }
        )

    return result


def definition_info(
    hass: HomeAssistant,
    runtime,
    definition: AppDefinition,
    app_key: str | None = None,
) -> dict:
    """What an app's x-docker-apps says it needs and adds: the same in the install
    and the about dialog."""
    data = runtime.docker.data
    return {
        # ports and devices are looked at by ws_requirements: it takes a while
        "requires": runtime.manager.requirement_states(definition, data, app_key),
        "jobs": [job_info(name, job) for name, job in definition.jobs.items()],
        "variants": [v.info() for v in definition.variants],
        "entities": [
            {"key": e.key, "name": e.name, "platform": e.platform}
            for e in definition.entities.values()
        ],
        "mqtt": (
            {"available": bool(mqtt_values(hass, definition.mqtt))}
            if definition.mqtt
            else None
        ),
    }


def repository_page(url: str) -> str | None:
    """Web page of a store repository; a GitHub archive link goes to the project."""
    if not url.startswith(("https://", "http://")):
        return None

    return re.sub(
        r"^(https://github\.com/[^/]+/[^/]+)/(archive|releases)/.*$", r"\1", url
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/app/action",
        vol.Required("app"): str,
        vol.Required("action"): vol.In(("start", "stop", "restart")),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_app_action(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Start, stop or restart an app, like its switch and button: also when the
    user disabled those entities."""
    _, runtime = get_runtime(hass)
    if runtime.read_only:
        connection.send_error(msg["id"], "read_only", "Docker Apps is read-only")
        return

    try:
        await runtime.manager.async_app_action(
            msg["app"], runtime.docker.data, msg["action"]
        )
    except (AppError, DockerError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    await runtime.docker.async_refresh()
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/app/services",
        vol.Required("app"): str,
        vol.Optional("language"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_app_services(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Services of an app, for the optional services dialog."""
    _, runtime = get_runtime(hass)
    app = runtime.docker.data.apps.get(msg["app"])
    if app is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "app not found")
        return

    try:
        services = await runtime.manager.async_services(app, msg.get("language"))
        variables = await runtime.manager.async_service_variables(app)
    except (AppError, ComposeError, OSError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    # the variables a store app asks for when one of its services is turned on
    for service in services:
        service["variables"] = [
            v for v in variables if service["name"] in (v["services"] or [])
        ]

    connection.send_result(msg["id"], services)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/app/variants", vol.Required("app"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_app_variants(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """The image variants of an app, the one in use and the one for this host."""
    _, runtime = get_runtime(hass)
    app = runtime.docker.data.apps.get(msg["app"])
    if app is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "app not found")
        return

    try:
        variants = await runtime.manager.async_variants(app)
    except (AppError, ComposeError, DockerError, OSError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    connection.send_result(msg["id"], variants)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/app/environment", vol.Required("app"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_app_environment(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Environment variables of each service of an app, for the settings dialog."""
    _, runtime = get_runtime(hass)
    app = runtime.docker.data.apps.get(msg["app"])
    if app is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "app not found")
        return

    try:
        environment = await runtime.manager.async_environment(app)
    except (AppError, ComposeError, OSError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    # what the store calls its variables: the same names as in the install dialog
    listed = installed_from(runtime, runtime.manager.get(app.key).store)
    environment["labels"] = {
        v.key: {"label": v.label, "secret": v.type in ("password", "random")}
        for v in (listed.variables if listed else [])
    }
    connection.send_result(msg["id"], environment)


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/app/volumes", vol.Required("app"): str}
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_app_volumes(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Mounts of each service of an app, and folders and volumes to add."""
    _, runtime = get_runtime(hass)
    app = runtime.docker.data.apps.get(msg["app"])
    if app is None:
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, "app not found")
        return

    try:
        volumes = await runtime.manager.async_volumes(app)
        suggestions = await runtime.manager.async_volume_suggestions(
            runtime.docker.data
        )
    except (AppError, ComposeError, DockerError, OSError) as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    connection.send_result(msg["id"], {**volumes, "suggestions": suggestions})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/resources"})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_resources(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    _, runtime = get_runtime(hass)
    if runtime.pruning:
        # Docker answers image and volume lists only after the clean-up: the last
        # lists now; the panel asks again when it ends
        connection.send_result(
            msg["id"],
            {
                **(runtime.resources or {"images": [], "volumes": [], "networks": []}),
                "pruning": True,
            },
        )
        return

    client = runtime.client
    try:
        images, volumes, networks = await asyncio.gather(
            client.async_images(), client.async_volumes(), client.async_networks()
        )
    except DockerError as err:
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
        return

    used_images = {c.image_id for c in runtime.docker.data.containers.values()}

    def resource(item: dict) -> dict:
        return {
            "name": item["Name"],
            "driver": item.get("Driver"),
            "project": (item.get("Labels") or {}).get(LABEL_PROJECT),
        }

    runtime.resources = {
        "images": [
            {
                "id": i["Id"],
                # images pulled by digest have no tag: show their repository
                "tags": i.get("RepoTags")
                or sorted({d.split("@", 1)[0] for d in i.get("RepoDigests") or []}),
                "size": i.get("Size", 0),
                "created": i.get("Created"),
                "in_use": i["Id"] in used_images,
            }
            for i in images
        ],
        "volumes": [resource(v) for v in volumes],
        "networks": [resource(n) for n in networks],
    }
    connection.send_result(msg["id"], {**runtime.resources, "pruning": False})


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/logs/subscribe",
        vol.Required("container"): str,
        vol.Optional("tail", default=200): vol.All(
            vol.Coerce(int), vol.Range(0, MAX_TAIL)
        ),
    }
)
@websocket_api.require_admin
@callback
def ws_logs_subscribe(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Stream log lines of one container until the panel unsubscribes."""
    _, runtime = get_runtime(hass)
    container = get_container(runtime, msg["container"])
    batch: list[str] = []

    def send(payload: dict) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], payload))

    def flush() -> None:
        if batch:
            send({"lines": list(batch)})
            batch.clear()

    async def flush_every_300ms() -> None:
        while True:
            await asyncio.sleep(0.3)
            flush()

    async def stream() -> None:
        timer = asyncio.create_task(flush_every_300ms())
        try:
            async for line in runtime.client.async_container_logs_follow(
                container.id, tail=msg["tail"], tty=container.tty
            ):
                batch.append(line)

            flush()
            send({"end": True})
        except Exception as err:  # noqa: BLE001
            send({"error": str(err)})
        finally:
            timer.cancel()

    connection.send_result(msg["id"])
    task = hass.async_create_background_task(stream(), f"{DOMAIN} logs {container.key}")
    connection.subscriptions[msg["id"]] = task.cancel
