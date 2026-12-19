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
| `sensor.<app>_status` | `running`, `partial`, `starting`, `unhealthy`, `stopped`, `updating` or `scheduled` (an app of [jobs](#jobs) only, while none runs). Jobs don't count for the others. The `containers` attribute lists each container's state, health, image, start time and restarts. |
| `sensor.<app>_cpu` | CPU of all containers of the app, in % of the whole host (all cores) |
| `sensor.<app>_memory` | Memory of all containers of the app |
| `switch.<app>_running` | Start or stop the whole app |
| `button.<app>_restart` | Restart the app |
| `button.<app>_run_<job>` | Run a [job](#jobs) now; the press waits until it is done |
| `update.<app>_update` | Only for managed apps, see [Updates](#updates) |
| `sensor.docker_<host>_running_containers` | Running containers on the host |
| `sensor.docker_<host>_images` | Images on the host |
| `sensor.docker_<host>_reclaimable_space` | Space that prune can free (checked hourly) |

Each app is a device, linked to the Docker host device. The device page has a **Visit** link to the app's web UI. When an app is removed, its device and entities are removed too. The MQTT devices of an app with `mqtt` show as connected via the app's device: the ones whose web link (`configuration_url`) is the app's web port, and the devices connected via those. The app card shows how many entities the app and these devices have, linked to the entities page.

## Updates

An app is managed while **Check for updates** is on in its **Settings…**:

| | Unmanaged | Managed |
| --- | --- | --- |
| Default for | Projects found on the host | Apps installed from a store, or projects you switch to managed |
| Status, CPU, RAM, logs, start/stop | Yes | Yes |
| Update checks and update entity | No | Yes |
| Changes your files | Never | Only when you press Install or Rollback |

For a managed app:

* **Same kind of tag:** `v2.1.0` moves to `v2.2.0`, never to `latest` or a release candidate. Floating tags such as `latest` are checked by image digest.
* **Same variant:** an image built for a CPU or GPU keeps its tag suffix: `v2.1.0-rknn` moves to `v2.2.0-rknn`. A service with [variants](#variants-of-a-service) keeps the one that runs.
* **Apps that require it:** the running apps that require the app (`requires`) are stopped before its update and started again after it, also when the update failed and was rolled back. The update dialog names them.
* **One app update:** all tracked services of the app move together. When the version comes from `.env` (`image: immich-server:${IMMICH_VERSION}`), the `.env` value changes; otherwise only the `image:` line changes, so comments and layout stay.
* **Untracked images:** databases (postgres, mysql, mariadb, mongo, ...) and caches (redis, valkey, memcached, ...) are not updated with the app. Change the list in the integration options, or use the **Track** toggle per service in the panel. Untracked services still show when a newer version exists, and can be updated alone.
* **Upstream compose (optional, per app):** the URL of the app's compose file for each release, with `{version}`, for example `https://github.com/immich-app/immich/releases/download/{version}/docker-compose.yml`. Services that the new version needs in a newer version are then updated with it. If it needs a new **database major version**, the update is **on hold**: Install is refused and a repair explains how to upgrade the database first.
* **Rollback:** before an update the compose files and `.env` are backed up in `<app>/.docker-apps/history/`. After the update every container must be running and healthy; otherwise the backup is restored automatically. Older versions can be installed again from the update entity (last 3 kept).
* **Home Assistant itself:** a short-lived container from the new Home Assistant image finishes the update and removes itself. Its update restarts Home Assistant, so it runs alone: not while other apps change, and other apps wait until it is done.
* **Side by side:** other apps update at the same time (also with **Update all**); one app runs one operation at a time.
* **Skip:** skip an app update in the panel or in **Settings > Updates** (both show the same); an untracked service update can be skipped in the panel. A newer version is offered again.
* **Store apps** are updated by their store, as one package. A service whose image you set in `compose.override.yaml` keeps it; it shows **Your version · store has …**. A newer image that the store hasn't adopted yet shows as **… upstream**, for information: it comes with a store update. The update dialog shows the store's `release_notes`, else the notes read from its `release_url` (a release of GitHub's or GitLab's API, or a text file).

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

The install dialog checks the app's ports first. When the web port is taken, the next free one is filled in; a taken fixed port blocks the install. A fixed container name (`container_name`) held by a container outside the app (a test container started by hand) stops an install or update before any change; the error names that container and its image. Apps that only work over HTTPS (linuxserver.io desktop images such as VS Code) open with `https://`. The dialog lists the [requirements](#requirements) with their state: a missing required app, device or port blocks the install until you turn on **Install anyway**. An install keeps running when the page is closed; the store shows it as **Installing…**, and a failed install leaves a notification.

## App settings

The app menu in the panel has dialogs for apps with a `compose.override.yaml` (every store app):

* **Variables & Passwords:** the environment variables of each container, as compose resolves them. Passwords are hidden until you show them; every value has a copy button.
* **About:** the store's description, notes and links, and, like the install dialog, what the app requires, its containers (optional ones on or off), its entities, the ports it publishes and the host access allowed on install.
* **Folders & volumes:** the folders and Docker volumes of each container. Add a host folder or a named volume, optionally read-only; suggestions list the folders of Home Assistant, the Docker volumes and the folders other apps use. The folders that come with the app are locked: removing them can lose the app's data.

Saving writes only your changes to `compose.override.yaml` and recreates the changed containers. If the new containers can't be created, the file is put back and the app keeps running as before.

* **Settings:** check for updates, show the app in the app launcher, and turn its optional services on or off (see below), saved together. The other services are listed for information. **Save** works only while something is changed, as in the other dialogs of the app menu. A service turned off is removed; its data stays for when it is on again. Turning off a service that another one needs asks first. Turning on a service of a store app asks for the variables of that service. A service with [variants](#variants-of-a-service) has a list to choose another one.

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
    - key: CEC_NAME
      label: Name on the TV
      service: cec            # asked only while the optional service cec is on

  requires:                  # started or checked before this app starts
    - app: mosquitto         # an installed app, by name or store id
      condition: healthy     # started (default) or healthy
      timeout: 2m            # default 2m
      start: true            # start it when it is stopped (default)
      required: true         # false: used when installed, else the app starts without it
    - port: 192.168.0.10:1883  # must answer before the app starts
    - device: /dev/cec1      # must exist on the host (default timeout 1m)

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
  db-arm:                    # runs in place of db on some hosts, see Variants of a service
    image: postgres-arm:16
    x-docker-apps:
      variant: { of: db, name: arm, when: arch:arm64 }
  backup:
    image: backup:1
    restart: "no"            # a job runs and stops
    x-docker-apps:
      job:                   # see Jobs below
        schedule: { at: "03:30", days: [mon, thu] }   # or { every: 6h }: a divisor of an hour or a day; none: on demand
        mode: exit           # exit (default): until it stops; duration: for run_for
        run_for: 30m         # for mode duration
        timeout: 1h          # mode exit: stopped and failed after this (default 1h)
        requires: [db]       # apps started for the run only, stopped after it
```

**Apps you write.** The app info works for your own compose projects too: the panel, the app launcher and the app's device show its `title` and `icon`, and **About…** shows its `tagline`, `description`, `category` and `website`. All are optional.

**Store format.** A Docker Apps repository holds one folder per app with a `compose.yaml` whose `x-docker-apps` has a `title`. Compose files use `${APP_DATA_DIR}` for the app's data folder and `${APP_PORT}` for the web port. `title`, `tagline`, `description`, `tips` and `release_notes` can be given per language (`title: {en: Wiki, bg: Уики}`). See [Create your own app repository](create-a-repository.md).

**Optional services.** A service with `optional: true` gets a switch in the install dialog and in **Settings…**. A service with a compose `profiles` key counts as optional and off. The choice is kept in `compose.override.yaml` as compose profiles (`profiles: [off]` for off), so `docker compose` on the host runs the same services. `optional: false` with `enabled: false` is refused. A service that depends on an optional one should mark it `required: false` (compose 2.20+): it starts after it when it is on, and alone when it is off, also with `docker compose` on the host. Without it, turning the optional service off asks first, as the other one needs it.

```yaml
services:
  app:
    depends_on:
      mosquitto: { condition: service_started, required: false }
```

**Variables of optional services.** A variable with `service:` (one service or a list) belongs to optional services: the install dialog shows it only while one of them is on, and it is required only then. Its default still goes to `.env`. Turning the service on later in **Settings…** asks for it. CasaOS and Runtipi stores have no such link.

### Requirements

Starting an app (its switch, the panel, an install, update or settings change) first starts or waits for the apps, ports and devices in `requires`, then starts its services in `depends_on` order with their conditions. A restart of Home Assistant's own app restarts the Home Assistant container last. The app card shows **waiting for …** meanwhile. An app with `required: false` (an MQTT broker the app can also find elsewhere) is started first when it is installed; when it isn't, the app starts without it. Apps that require each other are refused. Stopping or removing an app that others require warns first.

* **Devices.** `device: /dev/cec1` waits until the device exists on the Docker host, such as a USB adapter that shows up late after a boot. It is checked in a short-lived helper container from Home Assistant's own image, with the host's `/dev` mounted read-only (when Home Assistant is no container, it looks itself). Host folders are not requirements.
* **After a reboot.** Docker starts every app at once, so an app can start before what it requires is ready and stay broken. When an app started up to 10 minutes before an app it requires was ready (running, or healthy with `condition: healthy`), it is restarted once, after it. An app that requires another one restarted much later is left alone: it ran without it.
* **Updates.** The running apps that require an app are stopped while it updates or rolls back, and started again after it.
* **Missing on install.** An install is refused before anything is pulled while a required app is not installed, a device is not there or a port doesn't answer. A port is not judged while a required app is stopped, as it can be the port of that app. **Install anyway** (or `ignore_requirements: true` in `docker_apps.install`) installs the app without what is missing; this is remembered, so each later start goes on without it while it is missing. Only a port is still waited for when a required app was started just before, as it can be the port of that app; the app starts also when the port stays silent. An app with `start: false` counts as missing while it is stopped. Installing again into the folder of an earlier install checks the list as its `compose.override.yaml` has it. The MQTT integration is shown in the list, but never blocks an install.
* **Changing the list.** The panel only shows it, in **About…**. To change it, set `x-docker-apps: {requires: !override [...]}` in `compose.override.yaml`.

### Use another app's database

An app can use the database of another app instead of its own. You set it up by hand, and the app's package must allow it: its database is an [optional service](#the-x-docker-apps-block), the services that depend on it mark it `required: false`, and the database host, port, name, user and password are variables. Check also that the app supports the type and version of the other database, and the extensions it has: Immich, for example, needs its own PostgreSQL image.

1. Create a database and a user for the app in the other database.
2. Turn the app's own database off, in the install dialog or in **Settings…**.
3. Set the app's connection variables to the other database, reached in one of the two ways below.

Each app has its own Docker network, so the default port of a database is not reachable from other apps by itself.

* **Over a shared network** (no published port): the app joins the network of the database app, and the database host is the name of the database container, such as `postgres-db-1`. Don't use the service name: when both apps have a service `db`, it is not clear which one answers. In the app's `compose.override.yaml`, here for a database app `postgres` and a service `app`:

  ```yaml
  x-docker-apps:
    requires: !override        # replaces the package's list: repeat what it has
      - app: postgres          # starts first
        condition: healthy     # waits for its healthcheck, when it has one
  services:
    app:
      networks: { default: {}, postgres: {} }
  networks:
    postgres: { name: postgres_default, external: true }
  ```

* **Over the host:** the database app publishes its port, and the database host is the IP address of the Docker host, or `host.docker.internal` when the service has `extra_hosts: ["host.docker.internal:host-gateway"]`. A published port is usually open to your whole network too.

The data in the app's own database is not moved. An update of the database app affects every app that uses it; the ones that list it in `requires` are stopped meanwhile.

### MQTT

With `mqtt: true` (or the variable names: `mqtt: {host: MQTT_HOST, port: MQTT_PORT, username: MQTT_USERNAME, password: MQTT_PASSWORD, service: speaker}`), the install writes the broker of the Home Assistant MQTT integration to `.env` and gives those variables to the service (the `main` one by default) in `compose.override.yaml`. A broker on `localhost` is reached at `host.docker.internal`: the service also gets `extra_hosts: [host.docker.internal:host-gateway]` (it replaces the package's own `extra_hosts` of that service). A broken `compose.override.yaml` stops an install or update before any change; fix it first. Without the MQTT integration the app is installed as it is. The app announces its entities itself (MQTT discovery); don't declare the same ones as `entities`.

When the settings of the MQTT integration change (a new password, another broker), every app with `mqtt` gets the new values in its `.env` 10 seconds later, and the running ones are recreated with them. An app you wrote gets them only for the variables its `.env` already has.

### Variants of a service

Some services need another image on a chip or a GPU, often with devices and settings of its own: Immich's machine learning has `-rknn`, `-cuda` and `-openvino` images. Such a variant is a service of its own in the compose file, whose `variant` says which service it runs in place of and on what hardware. The two count as one service with one name: only one of them runs.

```yaml
services:
  immich-server:
    image: ghcr.io/immich-app/immich-server:v3.4.1
    depends_on:
      immich-machine-learning: { condition: service_started, required: false }

  immich-machine-learning:           # the default variant
    image: ghcr.io/immich-app/immich-machine-learning:v3.4.1
    container_name: immich_machine_learning
    volumes: ["model-cache:/cache"]
    x-docker-apps:
      optional: true                 # a switch for the service, whichever variant runs

  immich-machine-learning-rknn:
    extends: immich-machine-learning # the same volumes and container name
    image: ghcr.io/immich-app/immich-machine-learning:v3.4.1-rknn
    profiles: [rockchip]             # off with docker compose, unless chosen
    devices: ["/dev/dri:/dev/dri"]
    security_opt: [systempaths=unconfined, apparmor=unconfined]
    networks:
      default: { aliases: [immich-machine-learning] }
    x-docker-apps:
      variant:
        of: immich-machine-learning
        name: rockchip
        when: chip:rockchip          # or a list: any of them
```

* **On install** the first variant whose `when` the host has is chosen, else the default one. The install dialog shows the service once, with a list of its variants.
* **Later** choose another one in **Settings…** (or with `docker_apps.set_services`). Its container is made first, then takes the name and ports of the one that runs. When it doesn't start or isn't healthy, the one before it runs again. Folders and variables you added belong to one variant and don't move with the choice.
* **Updates** keep the variant that runs, also when the host has changed. An app whose two services become variants of one keeps the one that is on. When a new package drops the variant that runs, the default one runs.
* **Access to the host** (devices, security options) is asked only for the variant that runs. A variant that needs more asks for it when you choose it.
* **The place of the service.** Services that depend on the default one wait for the variant, and reach it by the default one's name. `docker compose` on the host needs the `aliases` and `required: false` lines of the example for the same.
* **Variables** with `service:` name the service of the variant they are for (`service: immich-machine-learning-rknn`); for all variants, list them.
* **Limits.** The main service can't have variants yet. A variant that is written wrong stays off, and the log names the problem.

The choice is kept in `compose.override.yaml` as compose profiles, like that of optional services. The conditions:

| Condition | The Docker host has |
| - | - |
| `arch:amd64`, `arch:arm64`, `arch:arm` | this CPU architecture (from Docker) |
| `chip:rockchip`, `chip:rk3588`, ... | this maker or chip in its device tree (`/proc/device-tree/compatible`) |
| `gpu:nvidia` | the NVIDIA runtime in Docker, or an NVIDIA graphics card |
| `gpu:amd`, `gpu:intel` | a graphics card of that maker (`/sys/class/drm`), or `/dev/kfd` for AMD |
| `gpu:rockchip` | a Rockchip NPU (`/dev/rknpu`) |

The hardware is read once, in a short-lived helper container like the one for devices.

### Jobs

A job is a service that runs on its schedule or on demand, then stops: a backup, a clean-up, a sync. It needs `restart: "no"` (or `on-failure`). Starting the app doesn't start it: an install or update makes its container without starting it. The app card lists each job with how its last run went, **Schedule…** and **Run now**; `button.<app>_run_<job>` runs it too.

* **Schedule.** The schedule is a Home Assistant automation made from the blueprint **Docker Apps job** (installed in `blueprints/automation/docker_apps/`). Change its trigger, conditions, time limit and what to do when it fails in the automation editor; Docker Apps makes the automation once and never writes it again. Its traces are the job's runs. A job of an app you wrote gets its automation when it is first seen, when it has a `schedule`. A store app's job gets one only when you tick it in the install dialog, or later with **Schedule…** (`docker_apps.schedule_job`); a deleted automation is not made again by itself. A job without `schedule` runs only on demand until you schedule it (daily at 03:00 to start with). Automations must be in `automations.yaml`, as the automation editor keeps them.
* **A run.** `docker_apps.run_job` starts the job (and the apps it requires for the run), waits, and returns `ok`, `exit_code`, `duration` and the last log lines. A run fails when the job stops with another code than 0, runs past its time limit (it is stopped), or doesn't start; the action then fails and fires `docker_apps_event` with `type: job`, `action: failed`.
* **Status.** The status of an app leaves its jobs out; an app of jobs only is `scheduled` while none runs, and counts as ready for apps that require it.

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

The card shows each app with **Show in app launcher** turned on (in **Settings…** in the app menu of the panel). The option is on by default for apps installed from a store, and off for other apps and for background apps (store apps without a web UI, such as an MQTT broker; the panel marks them **Background**). Tap an app to open its web UI; an app without a web port opens its details.

## Actions

| Action | Description |
| - | - |
| `docker_apps.logs` | Recent log lines of an app or a container (response) |
| `docker_apps.manage` | Turn Managed or Show in app launcher on or off, choose tracked services, tag filters, upstream compose URL |
| `docker_apps.update_services` | Update single services, also untracked ones |
| `docker_apps.set_environment` | Change environment variables of one service (kept in `compose.override.yaml`) |
| `docker_apps.set_volumes` | Set the folders and volumes of one service; the app's own ones must stay |
| `docker_apps.set_services` | Turn optional services on or off (`services: {db: false}`) and choose variants (`variants: {ml: rockchip}`), with `values` for the variables of services turned on. A variant that needs more access to the host needs `allow_host_access: true` |
| `docker_apps.run_job` | Run a job now and wait for it (response); `timeout` in seconds overrides the app's |
| `docker_apps.schedule_job` | Make the automation that runs a job on its schedule |
| `docker_apps.skip_update` | Hide the update of untracked services until a newer version comes (skip a whole app with its update entity) |
| `docker_apps.recreate` | Bring an app up again from its compose files (optionally pull first) |
| `docker_apps.container_start` / `_stop` / `_restart` | Control one container |
| `docker_apps.prune` | One or more kinds in one call, one after another, volumes first: volumes of containers removed in the same call stay. When a later kind fails, the response has `error` (without a response the action fails). Remove stopped containers, dangling or unused images, unused volumes, networks or build cache. Stopped apps (compose projects) stay unless you choose `containers_apps`; their compose files stay, and store apps can be installed again. |
| `docker_apps.check_updates` | Check for updates now (optionally refresh the repositories) |
| `docker_apps.install` / `docker_apps.uninstall` | Install a store app (with `services`, `variants`, the jobs to `schedules`, and `ignore_requirements` to install without what is missing), or remove an app and the automations of its jobs |

Read logs in a script:

```yaml
action: docker_apps.logs
data:
  app: immich
  tail: 50
response_variable: result
```

## Events

Container events are fired as `docker_apps_event` (`app`, `container`, `service`, `action`, `type`), for example `action: unhealthy`, `die`, `oom` or `start`. A failed [job](#jobs) fires one with `type: job`, `action: failed`, `error` and `exit_code`:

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
