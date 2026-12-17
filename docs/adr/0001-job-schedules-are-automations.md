# Job schedules are Home Assistant automations made from a blueprint

The integration has no scheduler of its own. Each Job gets one automation in
`automations.yaml`, with the id `docker_apps_<app>_<service>`, made from the blueprint
`docker_apps/run_job.yaml`. The blueprint holds the fixed part: it calls
`docker_apps.run_job`, runs the user's failure actions and fails the run when the job fails.
The automation holds the parts the user may change: the trigger, the conditions, the
timeout and the failure actions. We chose this so that users edit schedules in the
automation editor they already know. Home Assistant then gives each Job its last run, its
traces, its logbook entries and its enabled or disabled state at no cost to us.

## Considered Options

- **A scheduler inside the integration** (time listeners from the x-docker-apps block): full
  control, but run history, traces and the editor would all have to be built in the panel.
- **Cron expressions in `x-docker-apps`**: dropped together with the own scheduler.
  `at` + `days` or `every` maps to Home Assistant's time and time pattern triggers;
  anything else the user writes in the automation.
- **A plain automation without a blueprint**: the user could break the run logic by
  editing it. The blueprint keeps that logic out of reach.
- **Creating the automation through the automation editor's config API**: that API is
  internal to the frontend and not meant for integrations. Writing `automations.yaml` and
  calling `automation.reload` is what the editor does itself.

## Consequences

- Jobs are scheduled only when Home Assistant has an `automations.yaml` (the default
  setup). Otherwise the integration logs a warning once, and Jobs still run from the Run
  button and the `run_job` action.
- The integration writes an automation once and never overwrites it, so user edits
  survive updates. An automation the user deletes is not recreated. **Schedule…** in the
  panel or the `schedule_job` action creates it again. Uninstalling the app deletes it.
- A Job's run history belongs to the automation. A run started from the Run button or the
  action has no trace. Its failure shows only as a `docker_apps_event` with type `job` and
  action `failed`.
- Renaming the blueprint or its inputs breaks every automation made from it, so they are
  part of the public interface.
