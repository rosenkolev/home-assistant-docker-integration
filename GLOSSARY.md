<!-- cspell:words rockchip -->
# Docker Apps

A Home Assistant integration that monitors, installs, updates and controls the apps on a Docker host, from app stores or from the user's own compose files.

## Hosts and folders

**Docker host**:
The machine whose Docker engine the integration talks to. Each **App** is a device linked to it.
_Avoid_: server, node

**Apps folder**:
The host folder that holds one folder per **App**, each with its compose files.

**App data folder**:
The host folder that holds the data of apps installed from an **App store**.

**Host access**:
What a **Store app** may reach on the **Docker host** beyond its own folders and ports: host folders, devices, extra ports. The user allows it on install.

## Stores

**App store**:
One source of **Store apps**: a CasaOS, Runtipi or Docker Apps repository the user adds.
_Avoid_: repository, store repository

**Catalog**:
All **Store apps** of all added **App stores** together.

**Store app**:
An app as an **App store** offers it, before or after it is installed.

## Apps

**App**:
A compose project, or a single container outside any project, on the **Docker host**. It is the unit the user starts, stops and updates.
_Avoid_: project, stack

**Service**:
One compose service of an **App**, run as one or more containers.

**Background app**:
An **App** without a web UI, such as an MQTT broker. It is hidden from the app launcher by default.
_Avoid_: service, headless app

**Managed app**:
An **App** whose updates the integration checks and installs. Store apps are managed; apps found on the host are not, until the user switches them.
_Avoid_: tracked app

**Compose override**:
The user's own changes to an **App**, kept apart from the **Package** so they survive updates.
_Avoid_: user config, local changes

**x-docker-apps block**:
The part of a compose file that tells the integration what it can't learn from compose: app info, **Requirements**, entities, and per-service settings.
_Avoid_: definition, metadata

**Optional service**:
A service of an **App** that the user can turn on or off. A service that is off keeps its data.

**Untracked service**:
A service of a **Managed app** that does not move with the app's updates, such as a database or a cache. It can be updated alone.
_Avoid_: untracked image

**Requirement**:
An **App**, a port or a **Device requirement** that must be up before another **App** starts. The app's author sets it; an optional one is used only when it is there.
_Avoid_: dependency (that word is for compose `depends_on` between services of one app)

**Device requirement**:
A device on the **Docker host**, such as `/dev/cec1`, that must exist before an **App** starts. Host folders are never requirements.

**Ignored requirement**:
A **Requirement** that was missing when the user installed the **App** anyway. The app starts without it while it is missing.
_Avoid_: forced install

**Dependent app**:
An **App** that has another **App** as a **Requirement**. It is stopped while that app updates and started again after.

**Job**:
A **Service** that runs only on its schedule or on demand, then stops. Starting its **App** does not start it.
_Avoid_: cron job, task, scheduled app

**Schedule**:
When a **Job** runs. It lives in a Home Assistant automation that the user can edit; the integration creates it once and never overwrites it.

**Service variable**:
An install variable that belongs to an **Optional service**. It is asked for only when that service is on.

## Updates

**App update**:
Moving an **App** to a new version: all its tracked **Services** change together, never one at a time.
_Avoid_: package update

**Variant**:
A **Service** that runs in place of another one on a host with some chip or GPU. The two count as one service: only one of them runs, under one name. The host hardware decides on install unless the user chooses; an **App update** keeps the variant.
_Avoid_: flavor, edition, image variant

**Upstream compose**:
The compose file the app's own project publishes for each release, used to see what a new version needs.

**Rollback**:
Going back to the compose files and variables an **App** had before an update. It happens automatically when an update leaves a container down or unhealthy.
