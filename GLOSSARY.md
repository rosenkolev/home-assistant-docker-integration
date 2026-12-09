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
An **App** or a port that must be up before another **App** starts.
_Avoid_: dependency (that word is for compose `depends_on` between services of one app)

## Updates

**App update**:
Moving an **App** to a new version: all its tracked **Services** change together, never one at a time.
_Avoid_: package update

**Variant**:
A build of an image for a CPU or GPU, shown as a tag suffix (`-rockchip`, `-rknn`). An **App update** keeps the variant.
_Avoid_: flavor, edition

**Upstream compose**:
The compose file the app's own project publishes for each release, used to see what a new version needs.

**Rollback**:
Going back to the compose files and variables an **App** had before an update. It happens automatically when an update leaves a container down or unhealthy.
