<!-- cspell:words Ollama -->

# A variant for a chip or GPU is a service of its own

A variant is a full service in the compose file. Its `x-docker-apps.variant` names the
service it runs in place of and the hardware it is for. Only one service of such a group
runs, and the panel shows the group as one service. The first design listed tag suffixes
for the app's images (`{tag}-rockchip`). It was never released: the Rockchip builds of
Immich's machine learning and of go2rtc also need devices and security options, so another
tag alone left the NPU and the encoder unused.

## Considered Options

- **Tag suffixes for the images of the app**: short, but a variant can change nothing
  else. Giving every host the devices and security options of Rockchip would make the app
  less safe where they have no use.
- **A list of settings per variant inside `x-docker-apps`**: one service in the file, but a
  second way to write compose settings, which `docker compose` would not read.
- **A separate app per variant**, as StartOS packages do: simple to pick, but changing the
  variant would mean another app with another data folder.
- **Two optional services with a switch each**, as the store had: nothing to build, but both
  could run at once, and the user had to know which one fits the host.

Compose files of other projects already write variants as services, for example n8n's AI
starter kit with one Ollama service per GPU maker and a profile for each.

## Consequences

- The choice is kept as compose profiles in `compose.override.yaml`, like that of optional
  services, so `docker compose` on the host runs the same services. Apps whose two services
  become variants keep what runs without a migration.
- A variant repeats the settings of the default service, or takes them with `extends`.
  `extends` is therefore resolved in each compose file before the override is merged, as
  Docker Compose does.
- What a user adds to one variant in `compose.override.yaml` does not move with the choice.
- Variants can share a container name and ports, so a switch stops the running one before
  it starts the other, and brings it back when that fails.
- The main service can't have variants yet: its web port, version and MQTT settings would
  have to follow the choice.
