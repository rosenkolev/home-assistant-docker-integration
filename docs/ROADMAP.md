<!-- cspell:words Coolify Dokploy Komodo Chadburn cronify -->
# Roadmap

Planned features, not built yet. What is built is in the [reference](REFERENCE.md).

## Scheduled apps

Run an app on a schedule: start it, let it run, stop it. For example, a sync that copies files every night, a backup, or a check.

### What exists

- CasaOS (`x-casaos`) and Runtipi (`config.json`, `x-runtipi`) have no field for a schedule. Their own scheduled backups and updates use a host crontab.
- Other tools keep the schedule outside the app's files: Coolify and Dokploy scheduled tasks, Komodo procedures, Synology Task Scheduler, host cron.
- Scheduler containers (Ofelia, Chadburn, cronify, deck-chores) read labels, but they need the Docker socket, and Home Assistant doesn't see their jobs.
- What the integration has today: a switch per app, a status sensor, and the `docker_apps_event` event with `exit_code`. A Home Assistant automation can already start an app and react when it exits.

### Design

Job settings per service in `x-docker-apps`, next to `description` and `optional`:

```yaml
name: photos-sync

x-docker-apps:                 # app info, for apps that are not from a store
  title: Photos Sync
  description: Copies photos to the Immich library every night.
  icon: https://example.com/icon.png
  category: Backup

services:
  sync:
    image: rclone/rclone:1.71.2
    restart: "no"              # a job: Docker must not start it again
    command: sync remote:photos /data/photos --config /config/rclone.conf
    volumes:
      - ./config:/config
      - /mnt/nas/photos/external:/data/photos
    x-docker-apps:             # job settings, per service
      schedule: "0 3 * * *"    # cron, or "daily 03:00", "every 6h"
      mode: exit               # exit: runs until the command ends
                               # duration: stops after run_for, e.g. run_for: 30m
      timeout: 2h              # stopped if still running after this
      on_failure: notify       # notification when the exit code is not 0
```

- The app's `compose.yaml` and the user's `compose.override.yaml` use the same block. A schedule set in the panel goes to the override and wins, so it stays after updates.
- A schedule that comes with a store app is a suggestion. It runs only after the user confirms it, like host access.
- Job services are not started on install. A "Run now" button starts one outside its schedule.
- A job can require an app only for its run: the app is started for the job and stopped after, when it was stopped before.

### To do

- [ ] Read the job settings and keep them through store installs.
- [ ] A "job" setting per service that writes `restart: "no"` to the override.
- [ ] Show the last run on the app card: finished, failed with the exit code, and when.
- [ ] Schedule dialog in the panel: schedule, mode, timeout, notification. It writes to the override.
- [ ] Run the schedules with Home Assistant time tracking. Stop on timeout; notify on failure.
- [ ] "Run now" button and a service action.
- [ ] A Home Assistant blueprint for users who want the schedule as an automation.
- [ ] App info (`title`, `description`, `icon`, `category`) from `x-docker-apps` in the panel for apps that are not from a store.
- [ ] Document it in `docs/REFERENCE.md`.

## Optional services

### Shared database

Use a database of another app instead of the app's own. The app says which service is its database and which variables point to it:

```yaml
services:
  db:
    image: postgres:16
    x-docker-apps:
      description: The app's own database.
      optional: true
      replaces: database      # can be replaced by a shared database
      variables: [DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME]
```

- On install the user chooses "own database" or a database from another installed app. The integration turns the service off, sets the variables, joins the network of the other app, and adds a `requires` entry for that app.

### To do

- [ ] Shared database (`replaces`, `variables`): pick a database from another app, set the variables, join its network. Check the version and that it is reachable.
- [ ] `required: false` in the override for services that depend on one that is off, so `docker compose` on the host accepts it too (Docker Apps already starts them).

## Dependencies

- [ ] After a Docker or host restart, restart services that started before their dependency was healthy. Docker starts all containers with a restart policy at once, in no order.
- [ ] Requirements on host folders (`host: /mnt/nas/media`): a folder that must be mounted.
- [ ] Ask before updating an app that others require; stop and start dependents around a database update.
- [ ] Requirements editable in Settings (today: in `compose.override.yaml` by hand).

## App entities

- [ ] The broker again in `.env` when the MQTT integration changes it (today: on the next install or update).
