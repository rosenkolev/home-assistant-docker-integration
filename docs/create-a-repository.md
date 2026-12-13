---
title: Create your own app repository
---
<!-- cspell:words requarks fqdnip modernes Модерно уики -->

# Create your own app repository

A Docker Apps repository is a Git repository of plain compose files, one folder per app.

## Why not CasaOS or Runtipi format

Docker Apps installs from both, but `x-docker-apps` can also:

* declare Home Assistant entities from the app's API (sensor, switch, button, number), admin-only if needed
* start other apps first, or wait for a port (`requires`)
* get the Home Assistant MQTT broker on install
* have optional services the user turns on or off
* stay a plain compose file: `docker compose up` works as is
* live next to `x-casaos` or `x-runtipi`: they ignore it

## Layout

```text
my-apps/
├── repository.yaml     # store name (optional)
└── wiki/
    └── compose.yaml    # one app
```

* The app id is `id`, else the compose `name`, else the folder name.
* A compose file without `x-docker-apps.title` is skipped.

## Store name

`repository.yaml`:

```yaml
name: My Apps
description: Apps for the home
maintainer: your-github-name
```

Without it, the store is called `owner/repository`. A CasaOS `store-config.json` works too.

## An app

```yaml
services:
  wiki:
    image: requarks/wiki:2.5.300
    environment:
      DB_PASS: ${DB_PASSWORD}
    ports:
      - ${APP_PORT}:3000
    volumes:
      - ${APP_DATA_DIR}/data:/data

x-docker-apps:
  title: Wiki.js
  tagline: A modern wiki
  icon: https://example.com/wiki.png
  category: Productivity
  version: "2.5.300"    # shown to users; else the main service's image tag
  revision: 1           # goes up with each change of this file
  main: wiki            # service with the web UI
  port: "3080"          # default of ${APP_PORT}
  variables:
    - key: DB_PASSWORD
      label: Database password
      type: random      # generated, not asked
```

* `${APP_DATA_DIR}`: the app's data folder. Keep all data under it.
* `${APP_PORT}`: the web port the user picked.
* `variables`: asked on install, written to `.env`. Types: `text`, `password`, `email`, `number`, `url`, `ip`, `fqdn`, `fqdnip`, `boolean`, `random`.
* Other info keys: `id`, `description`, `tips`, `release_notes`, `release_url`, `author`, `website`, `source`, `architectures`, `path`, `scheme`.
* Entities, `requires`, `mqtt` and optional services: see [the reference](REFERENCE.md#the-x-docker-apps-block).

## Languages

`title`, `tagline`, `description`, `tips`, `release_notes` and a service's `description` take one text per language. English is the fallback.

```yaml
  tagline:
    en: A modern wiki
    de: Ein modernes Wiki
    bg: Модерно уики
```

CasaOS spelling (`en_US`, `de_DE`) works too.

## Test and publish

1. Push to GitHub.
1. **Settings > Devices & services > Docker Apps > Add app store**, format **Docker Apps**.
1. Install from **Apps > App store**.

A change to `compose.yaml` reaches users as an update when `revision` goes up; their `compose.override.yaml` and `.env` stay. Users see `version`, and which services get a new image. An older `version` is never offered. Without `revision`, a plain number `version` (`5`) numbers the packages, and without either every change of the file is an update. Pin image tags, change images that must match (a server and its workers) together, and never change `id` or rename services.

## Release notes

The update dialog shows what's new:

* `release_notes` in `x-docker-apps`, else
* `CHANGELOG.md` next to the app's compose file: the sections after the installed version, up to the new one. A heading names the version, and a new package of the same version adds its `revision`:

  ```markdown
  ## 3.1.0 (package 2)
  - The default country is now US. Installs that set one keep it.

  ## 3.1.0
  - First version
  ```

* and a link to `release_url` in `x-docker-apps`, when it is set.

Notes that can't be read are left out; the update is the same without them.
