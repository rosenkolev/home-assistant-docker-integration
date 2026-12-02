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
  version: "2.5.300"
  main: wiki            # service with the web UI, its image tag is the version
  port: "3080"          # default of ${APP_PORT}
  variables:
    - key: DB_PASSWORD
      label: Database password
      type: random      # generated, not asked
```

* `${APP_DATA_DIR}`: the app's data folder. Keep all data under it.
* `${APP_PORT}`: the web port the user picked.
* `variables`: asked on install, written to `.env`. Types: `text`, `password`, `email`, `number`, `url`, `ip`, `fqdn`, `fqdnip`, `boolean`, `random`.
* Other info keys: `id`, `description`, `tips`, `release_notes`, `author`, `website`, `source`, `architectures`, `path`, `scheme`.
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
1. **Settings > Devices & services > Docker Apps > Add app store repository**, format **Docker Apps**.
1. Install from **Apps > App store**.

A change to `compose.yaml` reaches users as an update; their `compose.override.yaml` and `.env` stay. A plain number `version` (`5`) must go up for that. Pin image tags, and never change `id` or rename services.
