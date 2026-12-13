<!-- cspell:words Уики mosquitto -->
# Docker Apps reference

Details for the [Docker Apps](https://github.com/rosenkolev/home-assistant-docker-integration#readme) integration. To publish your own apps, see [Create your own app repository](create-a-repository.md).

1. [Configuration](#configuration)
1. [Entities](#entities)
1. [Updates](#updates)
1. [App stores](#app-stores)
1. [App settings](#app-settings)
1. [The x-docker-apps block](#the-x-docker-apps-block)
1. [App launcher card](#app-launcher-card)
1. [Actions](#actions)
1. [Events](#events)

## Configuration

The setup asks for:

| Option | Default | Description |
| - | - | - |
| Docker URL | `unix:///var/run/docker.sock` | The socket, or a socket proxy such as `tcp://socket-proxy:2375` |
| Apps folder | found from your compose projects, else `/opt/docker-apps` | Host folder with one folder per app (`<app>/compose.yaml`) |
| App data folder | a sibling `volumes` folder if your apps use one, else `/opt/docker-apps-data` | Host folder for the data of apps installed from a store |
| Read-only | off | Monitor only: no switches, buttons or changing actions |

**Options** (the gear on the integration page): the same folders, read-only, how often to check for updates (default 6 hours) and the **untracked images** list (see [Updates](#updates)).

Both folders must be mounted into the Home Assistant container at the same path as on the host. Without the apps folder mount the integration still monitors apps, reads logs and starts or stops them. A repair issue tells you when a mount is missing.

## Entities

About **5 entities per app**, no matter how many containers the app has. Container details are attributes of the status sensor and are shown in the panel.

| Entity | Description |
| - | - |
| `sensor.<app>_status` | `running`, `partial`, `starting`, `unhealthy`, `stopped` or `updating`. The `containers` attribute lists each container's state, health, image, start time and restarts. |
| `sensor.<app>_cpu` | CPU of all containers of the app, in % of the whole host (all cores) |
| `sensor.<app>_memory` | Memory of all containers of the app |
| `switch.<app>_running` | Start or stop the whole app |
| `button.<app>_restart` | Restart the app |
| `update.<app>_update` | Only for managed apps, see [Updates](#updates) |
| `sensor.docker_<host>_running_containers` | Running containers on the host |
| `sensor.docker_<host>_images` | Images on the host |
| `sensor.docker_<host>_reclaimable_space` | Space that prune can free (checked hourly) |

Each app is a device, linked to the Docker host device. The device page has a **Visit** link to the app's web UI. When an app is removed, its device and entities are removed too. The MQTT devices of an app with `mqtt` show as connected via the app's device: the ones whose web link (`configuration_url`) is the app's web port, and the devices connected via those. The app card shows how many entities the app and these devices have, linked to the entities page.

## Updates

Each app has a **Managed** option:

| | Unmanaged | Managed |
| --- | --- | --- |
| Default for | Projects found on the host | Apps installed from a store, or projects you switch to managed |
| Status, CPU, RAM, logs, start/stop | Yes | Yes |
| Update checks and update entity | No | Yes |
| Changes your files | Never | Only when you press Install or Rollback |

For a managed app:

* **Same kind of tag:** `v2.1.0` moves to `v2.2.0`, never to `latest` or a release candidate. Floating tags such as `latest` are checked by image digest.
* **Same variant:** an image built for a CPU or GPU keeps its tag suffix: `v2.1.0-rknn` moves to `v2.2.0-rknn`.
* **One app update:** all tracked services of the app move together. When the version comes from `.env` (`image: immich-server:${IMMICH_VERSION}`), the `.env` value changes; otherwise only the `image:` line changes, so comments and layout stay.
* **Untracked images:** databases (postgres, mysql, mariadb, mongo, ...) and caches (redis, valkey, memcached, ...) are not updated with the app. Change the list in the integration options, or use the **Track** toggle per service in the panel. Untracked services still show when a newer version exists, and can be updated alone.
* **Upstream compose (optional, per app):** the URL of the app's compose file for each release, with `{version}`, for example `https://github.com/immich-app/immich/releases/download/{version}/docker-compose.yml`. Services that the new version needs in a newer version are then updated with it. If it needs a new **database major version**, the update is **on hold**: Install is refused and a repair explains how to upgrade the database first.
* **Rollback:** before an update the compose files and `.env` are backed up in `<app>/.docker-apps/history/`. After the update every container must be running and healthy; otherwise the backup is restored automatically. Older versions can be installed again from the update entity (last 3 kept).
* **Home Assistant itself:** a short-lived container from the new Home Assistant image finishes the update and removes itself. Its update restarts Home Assistant, so it runs alone: not while other apps change, and other apps wait until it is done.
* **Side by side:** other apps update at the same time (also with **Update all**); one app runs one operation at a time.
* **Skip:** skip an app update in the panel or in **Settings > Updates** (both show the same); an untracked service update can be skipped in the panel. A newer version is offered again.
* **Store apps** are updated by their store, as one package. A service whose image you set in `compose.override.yaml` keeps it; it shows **Your version · store has …**. A newer image that the store hasn't adopted yet shows as **… upstream**, for information: it comes with a store update. The update dialog shows the release notes: the store's `release_notes`, else the app's `CHANGELOG.md` in its store, and a link to the store's `release_url`.

## App stores

Add an app store in **Settings > Devices & services > Docker Apps > Add app store**. Known app stores are offered, or paste the URL of a repository or archive:

| Format | URL |
| - | - |
| CasaOS | a GitHub repository (`https://github.com/IceWhaleTech/CasaOS-AppStore`), or a `.zip`/`.tar.gz` archive |
| Runtipi | a GitHub repository (`https://github.com/runtipi/runtipi-appstore`) or an archive |
| Docker Apps | a repository of plain compose files (`compose.yaml`) with the app info in `x-docker-apps` (see [The x-docker-apps block](#the-x-docker-apps-block)) |

**Store name.** An app store can name itself: CasaOS in `store-config.json`, Docker Apps in `repository.yaml` (or `store-config.json`), both at the top of the repository. Runtipi app stores have no such file; they are called by their GitHub owner and name.

**Languages.** App names, taglines, descriptions, tips, release notes and service descriptions are shown in the language of your Home Assistant profile when the store has it (CasaOS and Docker Apps stores), else in English.

Installed apps are plain compose projects in `<apps folder>/<name>/`:

```text
compose.yaml            # from the store, replaced when the store has a new version
compose.override.yaml   # your changes (devices, extra volumes, ...), kept across updates
.env                    # variables and generated secrets
.docker-apps/           # store manifest and update history
```

Store apps are managed: when the store publishes a new version, it shows in **Settings > Updates**.

The install dialog checks the app's ports first. When the web port is taken, the next free one is filled in; a taken fixed port blocks the install. A fixed container name (`container_name`) held by a container outside the app (a test container started by hand) stops an install or update before any change; the error names that container and its image. Apps that only work over HTTPS (linuxserver.io desktop images such as VS Code) open with `https://`. An install keeps running when the page is closed; the store shows it as **Installing…**, and a failed install leaves a notification.

## App settings

The app menu in the panel has two dialogs for apps with a `compose.override.yaml` (every store app):

* **Settings & passwords:** the environment variables of each container, as compose resolves them. Passwords are hidden until you show them; every value has a copy button.
* **About:** the store's description, notes and links, and, like the install dialog, what the app requires, its containers (optional ones on or off), its entities, the ports it publishes and the host access allowed on install.
* **Folders & volumes:** the folders and Docker volumes of each container. Add a host folder or a named volume, optionally read-only; suggestions list the folders of Home Assistant, the Docker volumes and the folders other apps use. The folders that come with the app are locked: removing them can lose the app's data.

Saving writes only your changes to `compose.override.yaml` and recreates the changed containers. If the new containers can't be created, the file is put back and the app keeps running as before.

* **Services:** turn the optional services of an app on or off (see below). A service turned off is removed; its data stays for when it is on again. Turning off a service that another one needs asks first.

## The x-docker-apps block

Any compose file can carry an `x-docker-apps` block: an app from any store, or one you write. `docker compose`, CasaOS and Runtipi ignore it. It is read from the merged compose files, so `compose.override.yaml` can add to it or change it (entities and services per key). A part that is wrong is left out with a warning in the log; the rest of the app works.

```yaml
x-docker-apps:
  # app info, for the Docker Apps store format (other stores fill only gaps from it)
  title: Bluetooth Speaker
  tagline: Turn your server into a Bluetooth speaker
  description: Phones play to your server like to any Bluetooth speaker.
  tips: Pair a phone with the "Pair new phone" button.
  icon: https://example.com/icon.png
  category: Media
  version: "1.2"
  author: Rosen Kolev
  website: https://github.com/rosenkolev/bluetooth-to-speaker
  source: https://github.com/rosenkolev/bluetooth-to-speaker
  main: speaker              # the service with the web UI; its image tag is the version
  port: "8780"               # default of ${APP_PORT}, or the host port it publishes
  variables:                 # asked on install, written to .env
    - key: BT_NAME
      label: Name that phones show
      default: Speaker

  requires:                  # started or checked before this app starts
    - app: mosquitto         # an installed app, by name or store id
      condition: healthy     # started (default) or healthy
      timeout: 2m            # default 2m
      start: true            # start it when it is stopped (default)
      required: true         # false: used when installed, else the app starts without it
    - port: 192.168.0.10:1883  # must answer before the app starts

  mqtt: true                 # the broker of the MQTT integration, see below

  http:                      # for the entities below
    poll: /api/state         # polled JSON, on the app's web port (or `port:`)
    interval: 30s            # at least 5s
    timeout: 10s             # shorter than the interval

  entities:
    phone:
      platform: sensor
      name: Connected phone
      value: status.phone    # dot path in the polled JSON; list items by number
    pairing:
      platform: binary_sensor
      value: pairing_secs_left
    pair:
      platform: button
      name: Pair new phone
      icon: mdi:bluetooth-connect
      press: { path: /api/pair }
    reset:
      platform: button
      admin: true            # only administrators may press it
      press: { path: /api/reset }
    volume:
      platform: number
      value: volume
      min: 0
      max: 100
      step: 1
      set: { path: /api/volume, body: { volume: "{value}" } }
    jack:
      platform: switch
      value: outputs.0.enabled
      turn_on: { path: /api/outputs/enable, body: { device: jack, enabled: true } }
      turn_off: { path: /api/outputs/enable, body: { device: jack, enabled: false } }

services:
  db:
    image: postgres:16
    x-docker-apps:
      description: Holds the catalog.   # or one per language
      optional: true         # false (default): always on, no switch
      enabled: true          # false: off after install, can be turned on
```

**Store format.** A Docker Apps repository holds one folder per app with a `compose.yaml` whose `x-docker-apps` has a `title`. Compose files use `${APP_DATA_DIR}` for the app's data folder and `${APP_PORT}` for the web port. `title`, `tagline`, `description`, `tips` and `release_notes` can be given per language (`title: {en: Wiki, bg: Уики}`). See [Create your own app repository](create-a-repository.md).

**Optional services.** A service with `optional: true` gets a switch in the install dialog and in **Services…**. A service with a compose `profiles` key counts as optional and off. The choice is kept in `compose.override.yaml` as compose profiles (`profiles: [off]` for off), so `docker compose` on the host runs the same services. `optional: false` with `enabled: false` is refused. A service that depends on an optional one should mark it `required: false` (compose 2.20+): it starts after it when it is on, and alone when it is off, also with `docker compose` on the host. Without it, turning the optional service off asks first, as the other one needs it.

```yaml
services:
  app:
    depends_on:
      mosquitto: { condition: service_started, required: false }
```

**Dependencies.** Starting an app (its switch, the panel, an install, update or settings change) first starts or waits for the apps and ports in `requires`, then starts its services in `depends_on` order with their conditions. A restart of Home Assistant's own app restarts the Home Assistant container last. The app card shows **waiting for …** meanwhile. An app with `required: false` (an MQTT broker the app can also find elsewhere) is started first when it is installed; when it isn't, the app starts without it. Apps that require each other are refused. Stopping or removing an app that others require warns first.

**MQTT.** With `mqtt: true` (or the variable names: `mqtt: {host: MQTT_HOST, port: MQTT_PORT, username: MQTT_USERNAME, password: MQTT_PASSWORD, service: speaker}`), the install writes the broker of the Home Assistant MQTT integration to `.env` and gives those variables to the service (the `main` one by default) in `compose.override.yaml`. A broker on `localhost` is reached at `host.docker.internal`: the service also gets `extra_hosts: [host.docker.internal:host-gateway]` (it replaces the package's own `extra_hosts` of that service). A broken `compose.override.yaml` stops an install or update before any change; fix it first. Without the MQTT integration the app is installed as it is. The app announces its entities itself (MQTT discovery); don't declare the same ones as `entities`.

**Entities.** The platforms take only their own keys:

| Platform | Keys |
| - | - |
| `sensor` | `value`, `unit`, `device_class`, `state_class` |
| `binary_sensor` | `value` (on when not 0, empty, false or off), `device_class` |
| `button` | `press`, `admin` |
| `number` | `value`, `set`, `min`, `max`, `step`, `unit`, `admin` |
| `switch` | `value`, `turn_on`, `turn_off`, `admin` |

All take `name` and `icon`. A command is `{path, port, method, body}`; the method is POST unless set; `{value}` in the body is the number set. Quote the keys `on`, `off`, `yes` and `no` in a body (`{"on": true}`): YAML reads them as true and false, and such a command is refused. Requests go to the address Home Assistant reaches the Docker host at (itself on the host network, else its network's gateway), on the command's `port`, else `http.port`, else the app's web port. A store app may call the TCP ports its containers publish (a UDP port doesn't count); any other port it names (an app on the host network, a second API port) is listed with its host access on install and only used once the user allows it. Apps you wrote yourself may call any port. One poll per app feeds all its entities; a command polls again at once. While the app is stopped, its entities are unavailable. Values are cut to 255 characters; a unit that doesn't fit the device class leaves that entity out. The unique id is made of the app and the key: renaming the key makes a new entity, and an entity whose key goes away is removed. Everyone can use these entities, except a `button`, `number` or `switch` with `admin: true`: only administrators (and automations and scripts) can use it. To make an entity of a store app admin-only, set `admin: true` for its key under `x-docker-apps.entities` in `compose.override.yaml`. In read-only mode only sensors and binary sensors are added.

## App launcher card

```yaml
type: custom:docker-apps-card
title: Apps          # optional
show_stopped: true   # optional, false hides stopped apps
show_usage: false    # optional, true shows CPU and memory under each app
```

The options can also be set in the card's visual editor. CPU is in % of the whole host.

The card shows each app with **Show in app launcher** turned on (in the app menu of the panel). The option is on by default for apps installed from a store, and off for other apps and for background apps (store apps without a web UI, such as an MQTT broker; the panel marks them **Background**). Tap an app to open its web UI; an app without a web port opens its details.

## Actions

| Action | Description |
| - | - |
| `docker_apps.logs` | Recent log lines of an app or a container (response) |
| `docker_apps.manage` | Turn Managed or Show in app launcher on or off, choose tracked services, tag filters, upstream compose URL |
| `docker_apps.update_services` | Update single services, also untracked ones |
| `docker_apps.set_environment` | Change environment variables of one service (kept in `compose.override.yaml`) |
| `docker_apps.set_volumes` | Set the folders and volumes of one service; the app's own ones must stay |
| `docker_apps.set_services` | Turn optional services on or off (`services: {db: false}`) |
| `docker_apps.skip_update` | Hide the update of untracked services until a newer version comes (skip a whole app with its update entity) |
| `docker_apps.recreate` | Bring an app up again from its compose files (optionally pull first) |
| `docker_apps.container_start` / `_stop` / `_restart` | Control one container |
| `docker_apps.prune` | One or more kinds in one call, one after another, volumes first: volumes of containers removed in the same call stay. When a later kind fails, the response has `error` (without a response the action fails). Remove stopped containers, dangling or unused images, unused volumes, networks or build cache. Stopped apps (compose projects) stay unless you choose `containers_apps`; their compose files stay, and store apps can be installed again. |
| `docker_apps.check_updates` | Check for updates now (optionally refresh the repositories) |
| `docker_apps.install` / `docker_apps.uninstall` | Install a store app, or remove an app |

Read logs in a script:

```yaml
action: docker_apps.logs
data:
  app: immich
  tail: 50
response_variable: result
```

## Events

Container events are fired as `docker_apps_event` (`app`, `container`, `service`, `action`, `type`), for example `action: unhealthy`, `die`, `oom` or `start`:

```yaml
triggers:
  - trigger: event
    event_type: docker_apps_event
    event_data:
      action: unhealthy
actions:
  - action: notify.notify
    data:
      message: "{{ trigger.event.data.container }} is unhealthy"
```
