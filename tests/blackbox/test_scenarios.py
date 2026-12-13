"""Black-box scenarios: install, update and recover apps from app stores.

Each folder in scenarios/ is one scenario: `given.yaml` says what the stores have
and which steps run, `expected.yaml` what the result is after each step. The test
looks only at results, never at how they are reached:

  containers  what the (fake) Docker engine runs: image, state, ports, mounts,
              environment, restart policy
  files       the app's files: compose.yaml (its services), .env, the override
  history     the versions an app can be rolled back to
  update      what Home Assistant offers: installed, latest, the services that change
  dialog      what the install dialog offers (install steps)
  error       why a step was refused

A container, file or app history that didn't change since the step before says
`unchanged`, and so does a section where nothing changed. Random secrets
show as <secret>. Host paths are as on a NAS: apps in /srv/apps, data in /srv/data.

Write the expected files from the real results, then review them in git diff:

    UPDATE_EXPECTED=1 pytest tests/blackbox

given.yaml:

    stores:                    # store states, by name
      v1: {kind: docker_apps, files: {Apps/a/docker-compose.yml: "..."}}
      v2:                      # v1 with these texts replaced in its files (each
        from: v1               # must be there), and maybe files added or replaced
        replace: {"whoami:v1.10.0": "whoami:v1.10.1", "revision: 1": "revision: 2"}
        files: {Apps/a/CHANGELOG.md: "..."}
    registry:                  # tags the registries have
      traefik/whoami: [v1.10.0, v1.10.1]
    host:                      # containers running before the first step
      - {name: other, image: nginx, ports: [8080]}
    steps:
      - install: {store: v1, app: a, name: x, values: {K: v}, services: {s: false}}
      - environment: {app: x, service: s, set: {K: v}, remove: [K]}
      - volumes: {app: x, service: s, add: [{source: /srv, target: /srv}]}
      - override: {app: x, set: {services: {s: {image: ...}}}}  # edited by hand
      - check: {store: v2, app: x}
      - update: {store: v2, app: x}
      - rollback: {app: x, version: "1.0"}
      - unhealthy: [image:tag]                       # from now on these fail health
      - remove: other                                # a container of the host
"""

from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

import pytest
import yaml

from custom_components.docker_apps import apps as apps_module
from custom_components.docker_apps._paths import PathMap
from custom_components.docker_apps._store import StoreApp, parse_archive
from custom_components.docker_apps.apps import AppError, AppManager
from tests.fake_docker import FakeDocker, FakeRegistry
from tests.unit.test_apps import MemoryStore, fake_hass

SCENARIOS = Path(__file__).parent / "scenarios"
UPDATE = bool(os.environ.get("UPDATE_EXPECTED"))


class Engine(FakeDocker):
    """The fake engine, with containers of some images failing their health check."""

    def __init__(self):
        super().__init__()
        self.unhealthy: set[str] = set()

    async def async_container_action(self, id: str, action: str) -> None:
        await super().async_container_action(id, action)
        container = self._get(id)
        if container["State"] == "running" and container["Image"] in self.unhealthy:
            container["Status"] = "Up 1 second (unhealthy)"


def store_states(stores: dict) -> dict[str, dict]:
    """The store states of given.yaml, with the ones made `from` another worked out."""
    done: dict[str, dict] = {}
    for name, store in stores.items():
        if base := store.get("from"):
            files = dict(done[base]["files"])
            for old, new in (store.get("replace") or {}).items():
                if not any(old in text for text in files.values()):
                    raise ValueError(f"store {name}: {old!r} is not in {base}")

                files = {path: text.replace(old, new) for path, text in files.items()}

            files.update(store.get("files") or {})
            store = {"kind": store.get("kind") or done[base]["kind"], "files": files}

        done[name] = store

    return done


def read_store(store: dict) -> dict[str, StoreApp]:
    """The apps of a store state, read as a downloaded store archive is."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for path, text in store["files"].items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(f"store-main/{path}")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

    apps = parse_archive(raw.getvalue(), store["kind"], "store")
    return {app.app_id: app for app in apps}


class Scenario:
    def __init__(self, given: dict, root: Path):
        self.given = given
        self.root = root
        self.stores = {
            name: read_store(s)
            for name, s in store_states(given.get("stores") or {}).items()
        }
        # generated values: shown as <secret>
        self.secrets = {
            v.key
            for apps in self.stores.values()
            for app in apps.values()
            for v in app.variables
            if v.type == "random"
        }
        self.engine = Engine()
        for container in given.get("host") or []:
            self.engine.add_container(
                container["name"],
                container["image"],
                ports=[
                    {"PrivatePort": p, "PublicPort": p, "Type": "tcp"}
                    for p in container.get("ports") or []
                ],
            )

        self.manager: AppManager | None = None
        self.last: dict = {}

    async def setup(self) -> None:
        # host paths as on the NAS: /srv is the test folder
        self.manager = AppManager(
            fake_hass(),
            "entry",
            self.engine,
            FakeRegistry(self.given.get("registry") or {}),
            "/srv/apps",
            "/srv/data",
        )
        await self.manager.async_setup()
        self.manager.paths = PathMap([("/srv", self.root.as_posix())])

    # --- steps ---

    async def run(self, step: dict) -> dict:
        ((action, args),) = step.items()
        self.result = {"step": f"{action} {describe(args)}".strip()}
        try:
            self.result |= await getattr(self, f"step_{action}")(args) or {}
        except AppError as err:
            self.result["error"] = str(err)

        return self.result | self.snapshot()

    async def data(self):
        return await self.manager.client.async_fetch()

    async def step_install(self, args: dict) -> dict:
        store_app = self.stores[args["store"]][args["app"]]
        data = await self.data()
        dialog = await self.manager.async_check_ports(
            store_app, data, name=args.get("name")
        )
        # shown also when the install is refused
        self.result["dialog"] = {
            k: v for k, v in dialog.items() if v not in (None, [], {}, False)
        }
        await self.manager.async_install_store_app(
            store_app,
            app_key=args.get("name"),
            values=args.get("values"),
            data=data,
            services=args.get("services"),
            allow_host_access=True,
        )

    async def step_environment(self, args: dict) -> None:
        data = await self.data()
        await self.manager.async_set_environment(
            data.apps[args["app"]],
            args["service"],
            args.get("set") or {},
            data,
            remove=args.get("remove"),
        )

    async def step_volumes(self, args: dict) -> None:
        data = await self.data()
        app = data.apps[args["app"]]
        mounts = (await self.manager.async_volumes(app))["services"][args["service"]]
        await self.manager.async_set_volumes(
            app, args["service"], [*mounts, *args["add"]], data
        )

    async def step_override(self, args: dict) -> None:
        """compose.override.yaml edited by hand: `set` is merged into it."""
        path = self.root / "apps" / args["app"] / "compose.override.yaml"
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        merged = merge(yaml.safe_load(text) or {}, args["set"])
        path.write_text(yaml.safe_dump(merged, sort_keys=False), encoding="utf-8")

    async def _check(self, args: dict):
        catalog = {app.id: app for app in self.stores[args["store"]].values()}
        updates = await self.manager.async_check_updates(await self.data(), catalog)
        return updates[args["app"]]

    async def step_check(self, args: dict) -> dict:
        return {"update": offer(await self._check(args))}

    async def step_update(self, args: dict) -> dict:
        update = await self._check(args)
        if not update.has_update:
            raise AppError("no update offered")

        data = await self.data()
        await self.manager.async_update(data.apps[args["app"]], update, data)
        return {}

    async def step_rollback(self, args: dict) -> None:
        data = await self.data()
        await self.manager.async_rollback(data.apps[args["app"]], args["version"], data)

    async def step_unhealthy(self, images: list[str]) -> None:
        self.engine.unhealthy.update(images)

    async def step_remove(self, name: str) -> None:
        for cid, container in list(self.engine.containers.items()):
            if container["Names"][0] == f"/{name}":
                del self.engine.containers[cid]

    # --- results ---

    def snapshot(self) -> dict:
        history = {
            key: self.manager.history_versions(key) for key in self.manager.settings
        }
        now = {
            "containers": self.containers(),
            "files": self.files(),
            "history": {key: history[key] for key in sorted(history) if history[key]},
        }
        result = {
            name: changed(self.last.get(name), value) for name, value in now.items()
        }
        self.last = now
        return result

    def containers(self) -> dict:
        out = {}
        for c in sorted(self.engine.containers.values(), key=lambda c: c["Names"][0]):
            config, host = c.get("Config") or {}, c.get("HostConfig") or {}
            env = dict(e.split("=", 1) for e in config.get("Env") or [])
            out[c["Names"][0][1:]] = drop_empty(
                {
                    "image": c["Image"],
                    "state": c["State"]
                    + (" (unhealthy)" if "unhealthy" in c["Status"] else ""),
                    "ports": sorted(
                        f"{p['PublicPort']}:{p['PrivatePort']}/{p['Type']}"
                        for p in c["Ports"]
                    ),
                    "mounts": sorted(
                        [*(host.get("Binds") or [])]
                        + [
                            f"{m.get('Source') or '<new volume>'}:{m['Target']}"
                            + (":ro" if m.get("ReadOnly") else "")
                            for m in host.get("Mounts") or []
                        ]
                    ),
                    "environment": dict(sorted(self.mask(env).items())),
                    "restart": (host.get("RestartPolicy") or {}).get("Name"),
                }
            )

        return out

    def files(self) -> dict:
        out = {}
        apps = self.root / "apps"
        for path in sorted(apps.glob("*/*")) if apps.exists() else []:
            if not path.is_file():
                continue

            text = path.read_text(encoding="utf-8")
            name = path.relative_to(self.root).as_posix()
            if path.name == ".env":
                values = dict(
                    line.split("=", 1)
                    for line in text.splitlines()
                    if "=" in line and not line.startswith("#")
                )
                out[name] = dict(sorted(self.mask(values).items()))
            elif path.name == "compose.yaml":
                # what runs: the services (the app info is the store's, read above)
                data = yaml.safe_load(text) or {}
                out[name] = {"name": data.get("name"), "services": data.get("services")}
            else:
                out[name] = yaml.safe_load(text)

        return out

    def mask(self, values: dict) -> dict:
        return {
            k: "<secret>" if k in self.secrets and v else v for k, v in values.items()
        }


def changed(last, now):
    """`unchanged` for what is as in the step before: a whole section, or one of
    its containers, files or apps."""
    if last == now:
        return "unchanged"

    if isinstance(last, dict) and isinstance(now, dict):
        return {
            k: "unchanged" if k in last and last[k] == v else v for k, v in now.items()
        }

    return now


def offer(update) -> dict:
    return drop_empty(
        {
            "available": update.has_update,
            "installed": update.installed_version,
            "latest": update.latest_version,
            "changes": [
                f"{s.service}: {s.current} -> {s.latest}" for s in update.targets
            ],
            # the user's image instead of the store's (its version)
            "held": {s.service: s.held for s in update.services if s.held},
            "upstream": update.upstream,
            # what's new: the store's notes, else its changelog; its link
            "notes": update.release_notes,
            "link": update.release_url,
            "blocked": update.blocked,
            "error": update.error,
        },
        keep=("available",),
    )


def merge(into: dict, values: dict) -> dict:
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(into.get(key), dict):
            merge(into[key], value)
        else:
            into[key] = value

    return into


def describe(args) -> str:
    if isinstance(args, dict):
        return " ".join(
            str(args[k]) for k in ("store", "app", "service", "version") if k in args
        )

    return " ".join(args) if isinstance(args, list) else str(args)


def drop_empty(values: dict, keep=()) -> dict:
    return {k: v for k, v in values.items() if k in keep or v not in (None, [], {}, "")}


@pytest.mark.parametrize(
    "folder", sorted(p for p in SCENARIOS.iterdir() if p.is_dir()), ids=lambda p: p.name
)
async def test_scenario(folder: Path, tmp_path, monkeypatch):
    monkeypatch.setattr(apps_module, "Store", MemoryStore)
    given = yaml.safe_load((folder / "given.yaml").read_text(encoding="utf-8"))
    scenario = Scenario(given, tmp_path)
    await scenario.setup()
    results = [await scenario.run(step) for step in given["steps"]]

    expected_file = folder / "expected.yaml"
    text = yaml.safe_dump(results, sort_keys=False, allow_unicode=True, width=100)
    if UPDATE or not expected_file.exists():
        expected_file.write_text(text, encoding="utf-8", newline="\n")
        if not UPDATE:
            pytest.fail(f"{expected_file.name} written: review it, then run again")

    expected = yaml.safe_load(expected_file.read_text(encoding="utf-8"))
    # step by step: a failure names the first step that differs, with its diff only
    for number, (result, want) in enumerate(zip(results, expected), 1):
        assert result == want, f"step {number}: {result['step']}"

    assert len(results) == len(expected), "a different number of steps"
