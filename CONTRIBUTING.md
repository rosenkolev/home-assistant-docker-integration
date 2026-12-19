<!-- cspell:words aiohttp -->
# Contributing

## Project Structure

The code is located at `custom_components/docker_apps`

```shell
custom_components/docker_apps
  |- brand/              #-> integration icon
  |- translations/       #-> UI strings
  |- www/                #-> Apps panel and app launcher card (Lit and web components, no build step)
  |- __init__.py         #-> setup, panel, repairs
  |- _docker_client.py   #-> async Docker Engine API client (aiohttp, unix socket or TCP)
  |- _compose.py         #-> compose engine in Python (load, interpolate, up, down, pull)
  |- _compose_file.py    #-> edit image tags in compose / .env files without reformatting
  |- _registry.py        #-> container registry client (tags, digests)
  |- _versions.py        #-> "same shape" tag versions
  |- _store.py           #-> store parsers (CasaOS, Runtipi, Docker Apps), normalized StoreApp, rendering
  |- _definition.py      #-> the x-docker-apps block: app info, optional services, variants, requires, MQTT, entities
  |- _variants.py        #-> the host's hardware, and the variant of a service for it
  |- _i18n.py            #-> texts given per language (stores, x-docker-apps)
  |- _access.py          #-> host access a store app asks for (shown before an install)
  |- _paths.py           #-> host path <-> Home Assistant container path mapping
  |- _selfupdate.py      #-> one-shot updater for the Home Assistant container
  |- _models.py          #-> data models
  |- apps.py             #-> AppManager: managed state, update checks, updates, rollback, installs
  |- catalog.py          #-> store repositories (download, cache)
  |- coordinator.py      #-> coordinators: Docker state + events, stats, disk, updates
  |- config_flow.py      #-> config flow, options flow, repository subentry flow
  |- services.py         #-> actions
  |- websocket.py        #-> websocket commands for the panel (state, store, resources, live logs)
  |- app_entities.py     #-> entities apps declare (x-docker-apps entities), over their HTTP API
  |- sensor.py, binary_sensor.py, switch.py, button.py, number.py, update.py #-> entities
  |- diagnostics.py      #-> diagnostics download
```

## Setup

1. Create virtual environment and install packages

   ```shell
   # setup venv
   python3 -m venv .venv

   # activate: shell
   source .venv/bin/activate

   # activate: powershell
   ./.venv/Scripts/activate.ps1

   # install requirements
   pip3 install -r ./requirements.txt

   # setup pre-commit
   pre-commit install
   ```

1. Run all checks

   ```shell
   ruff check . && coverage run --data-file reports/.coverage -m pytest -v -s && coverage report -m --data-file reports/.coverage
   ```

## Tests

Tests in `tests/unit` are plain pytest and run on every OS. They use `tests/fake_docker.py`, an in-memory Docker engine, and real files in `tmp_path`.

Write tests that don't depend on the OS: use POSIX-style host paths in strings and `tmp_path` for real files.

### Panel tests

The tests above check only the Python code. `tests/panel` checks the panel in a browser: it clicks through it with made-up data, and needs no Home Assistant, NAS or packages, only Node. It is not run on GitHub: run it after a change to the panel.

```shell
node tests/panel/serve.mjs
```

Then open <http://localhost:18999> and keep the tab in front (browsers slow hidden tabs down). The title says how many passed; `http://localhost:18999/?only=install` runs the tests with this in their name.

| File | What it is |
| - | - |
| `panel.test.mjs` | The tests: add new ones here |
| `fake-home-assistant.mjs` | The made-up data, and the answers of Home Assistant |
| `runner.mjs` | Opens the panel for a test, and clicks and types as a user |
| `serve.mjs` | Starts it all |

### Before a release

Run the manual scenarios of the [regression test plan](docs/TEST-PLAN.md) in the sandbox (`scripts/sandbox.sh`).
