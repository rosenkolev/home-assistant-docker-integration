<!-- cspell:words mosquitto whoami Uptime -->
<!-- markdownlint-disable MD032 MD036 -->
<!-- scenarios are bold lines with lists right under them -->
# Regression test plan

Manual scenarios for a full test in the sandbox (`scripts/sandbox.sh up`, `deploy`, `tunnel`), before a release.

* **Setup:** stores CasaOS official, Runtipi official and `rosenkolev/docker-apps-store` (Docker Apps).
* **Language:** run the panel scenarios in English, then the starred (★) ones in Bulgarian.
* **Panel:** first run the [panel tests](../CONTRIBUTING.md#panel-tests); they go through its screens and dialogs with made-up data.
* **Done when:** every scenario passes, and the Home Assistant log has no `docker_apps` errors.
* **Store versions (section 7):** serve the store as a tarball in the sandbox (`docker run -d --network host -v /workspace/store:/srv busybox httpd -f -p 18090 -h /srv`), add `http://127.0.0.1:18090/store.tar.gz` as a Docker Apps store, and replace the tarball for each store state, then **Check for updates**.

## 1. Setup and options

**Scenario: first setup finds the folders**
* Given compose projects in `/workspace/apps`
* When I add the Docker Apps integration
* Then the apps folder and the data folder are filled in from them

**Scenario: read-only mode**
* Given read-only is on in the options
* When I open the Apps panel
* Then apps show without start, stop, install or clean-up buttons
* And app entities that change something are not added

**Scenario: a missing folder mount**
* Given the apps folder is not mounted into Home Assistant
* Then a repair issue names the missing mount

## 2. Apps tab ★

**Scenario: apps with status and usage**
* Given running, stopped and unhealthy apps
* When I open the Installed tab
* Then each card shows status, CPU, memory, uptime and its containers
* And the tiles count apps, running containers, updates and reclaimable space

**Scenario: why a container failed**
* Given a container that exited with an error
* Then its card shows the last error line of its log

**Scenario: start, stop and restart**
* When I stop, start and restart an app
* Then its status follows within a few seconds
* And Home Assistant's own app can't be stopped
* And restarting Home Assistant's own app restarts the Home Assistant container last

**Scenario: logs**
* When I open the logs of an app
* Then live lines arrive, and Copy puts them on the clipboard
* When the container is gone meanwhile
* Then the log view shows an error line

**Scenario: managed and launcher**
* When I turn on "Check for updates" in Settings… for an unmanaged app and save
* Then its update entity appears
* When I turn on "Show in app launcher" there and save
* Then the launcher card lists it

**Scenario: tabs**
* Given I opened all three tabs once
* When I switch between them
* Then each shows its last data at once, without "Loading…", and refreshes after it
* When I reload the page
* Then the same tab opens

**Scenario: jobs** ★
* Given an app with a job that has a schedule, and one without
* Then its card lists both with when they run and how the last run went, and the status of the app leaves them out
* When I press Run now
* Then the row says "Running…", the other buttons of the app stay usable, and a toast says how long it took
* When the job fails
* Then the row shows its exit code and last log line

**Scenario: schedule a job** ★
* When I press Schedule… on a job
* Then the row says "On a schedule", and the link opens its automation
* When I turn that automation off
* Then the row says "Schedule off"

## 3. Dialogs ★

**Scenario: one dialog at a time**
* Given a slow reply (Folders & volumes of a large app)
* When I open it and at once open Stop on another app
* Then the second dialog shows after the first closes
* And no button stays disabled

**Scenario: background does not scroll**
* Given a dialog is open on a long page
* When I scroll with the mouse wheel or touch
* Then only the dialog scrolls

**Scenario: no closing during a save**
* Given an install is running
* When I press Esc or the close button
* Then the dialog stays open until the install ends

**Scenario: a save that fails**
* Given the save of a dialog fails
* Then a toast gives the reason, and the dialog stays open with what I typed

## 4. App store ★

**Scenario: browse and filter**
* When I search, pick a repository, a category, or "Installed"
* Then the list follows, and installed apps are marked

**Scenario: texts in my language**
* Given my profile language is Bulgarian (or German)
* Then app names, taglines and descriptions of Docker Apps and CasaOS stores show in it where the store has them
* And service descriptions show in it

**Scenario: store name**
* Then the repository filter shows "Rosen's Home Apps", "CasaOS official" and "Runtipi official"

**Scenario: a repository added again in another format**
* Given a repository added as CasaOS and then removed
* When I add it again as Docker Apps
* Then its apps show

**Scenario: refresh a repository**
* When I use Refresh on a repository in the integration page
* Then the app count in its title follows

**Scenario: a repository at a new URL**
* Given apps installed from a repository that moved or was renamed
* When I use Refresh on it and change its URL to the new address
* Then the repository loads from there and the apps keep their updates from it, with no "removed from the store" note

## 5. Install ★

**Scenario: install a simple app**
* When I install whoami from Runtipi
* Then it runs, its card links to its web UI, and its files are in `<apps>/whoami`

**Scenario: the web port is taken**
* Given another app uses the default web port
* Then the next free port is filled in
* When I type a taken port
* Then Install is disabled and "Use `<port>`" is offered

**Scenario: a fixed port is taken**
* Given port 1883 is in use
* When I install Eclipse Mosquitto
* Then the dialog says it can't be installed

**Scenario: host access**
* Given an app that mounts the Docker socket (Uptime Kuma)
* Then the dialog lists the access, and Install waits for "I trust this app"

**Scenario: existing data folder**
* Given the data folder of the new name has files
* Then Install waits for "Use the existing files"
* When I rename the app to another folder with files
* Then the tick is cleared

**Scenario: optional services**
* Given an app with optional services
* Then each has a switch, and the ones off by default are off
* When I install with one turned off
* Then its container is not created

**Scenario: requirements**
* Given an app that requires an app not installed
* Then the list marks it "not installed", and Install waits for "Install anyway"
* When I install it anyway
* Then it starts without that app, also on a later restart, and About says the requirement was ignored
* Given an app that requires a device which is not there
* Then the list says "checking…", then "not found", and Install waits for "Install anyway"
* Given Bluetooth to Speaker (Mosquitto with `required: false`)
* Then the list marks Mosquitto as optional
* And it installs without Mosquitto

**Scenario: MQTT**
* Given an app with `mqtt: true` and the MQTT integration set up
* Then the dialog says it connects to that broker, and the app gets its login in `.env`

**Scenario: entities**
* Given an app that declares entities
* Then the dialog lists them, and after install they appear on the app's device

**Scenario: an app without a web UI**
* Given Eclipse Mosquitto in the store
* Then its store row, card and About are marked "Background"
* When it is installed
* Then its card and device have no Open link, and it is not in the app launcher

**Scenario: a Runtipi app whose web UI is on port 3001**
* When I install Uptime Kuma
* Then it gets the store's web port, not a random one

**Scenario: jobs of a store app**
* Given a store app with a job that has a schedule
* Then the dialog lists the job, not ticked
* When I tick it and install
* Then its automation is made, and removing the app removes it

**Scenario: a failed install**
* Given an image that doesn't exist
* Then the install fails with the reason, and nothing is left behind

## 6. App settings ★

**Scenario: settings and passwords**
* When I open Variables & Passwords
* Then passwords are hidden, Show reveals them, and Copy copies any value (also over http)
* When I change a value and save
* Then only the changed container is recreated, and the change is in `compose.override.yaml`

**Scenario: folders and volumes**
* When I add a folder and save
* Then the container gets it, and the app's own folders can't be removed
* When I type a folder without pressing Add and save
* Then a warning asks first

**Scenario: services**
* When I turn an optional service off in Settings…
* Then its container is removed and its data stays
* When a required service needs it
* Then I am asked first

**Scenario: variants of a service**
* Given an app with a service that has a variant for this host's chip or GPU
* When I open its install dialog
* Then the service shows once, with the variant for this host chosen and the access it needs
* When I choose another variant in Settings…
* Then its container takes the place of the one that ran, and the app card shows the same service name
* When I choose one whose image doesn't exist, or that stops right after its start
* Then the change fails with the reason, and the variant that ran before runs again

**Scenario: about** ★
* When I open About of a store app
* Then I see the description, tips, links, store and version, at the top as in the install dialog
* And, read-only, the same sections as the install dialog: requirements, MQTT, containers with on/off, entities
* And the exposed ports and the host access allowed on install

## 7. Updates and rollback

**Scenario: store app update**
* Given a store app with a newer version in its store
* When I install the update
* Then it runs on the new version, and my override and `.env` stay

**Scenario: store has an older version**
* Given an app installed at 0.4.4 and the store offers 0.4.0
* Then no update is offered
* Given the store has no `version` or `revision` for the app (its package is a hash)
* Then no update is offered either

**Scenario: store app update with new images** ★
* Given a store app at v3.4.1 and its store at v3.4.2 with a new `revision`, two images changed
* Then the card says "Update available: v3.4.2" and "2 services change"
* When I expand the containers
* Then the two changed containers show their new tag, the others none
* And the update entity's release notes list the two services with the old and new tag

**Scenario: package update without a new version** ★
* Given a store app at v3.4.1 whose store raised only the `revision`
* Then the card says "New revision of v3.4.1", never a hash
* And it says which services get a new image, or "No new images, only the app's settings change"
* When I update
* Then the app runs the new package, and my override and `.env` stay
* And no update is offered after it

**Scenario: same revision**
* Given the store's compose file changed but its `revision` did not
* Then no update is offered

**Scenario: installed before the store had revisions**
* Given an app installed from a store without `revision`, and the store now has `revision: 1` at the same version
* Then no update is offered
* When the store raises the revision or the version
* Then the update is offered

**Scenario: skip a package update**
* When I skip a package update
* Then it is hidden
* When the store raises the revision again
* Then the new one is offered

**Scenario: a broken override**
* Given `compose.override.yaml` is not valid YAML
* When I update
* Then it is refused before any change, with "fix it first"

**Scenario: update that fails**
* Given a new version that doesn't come up healthy
* Then the update is rolled back, and the app runs the old version

**Scenario: rollback**
* When I roll back to an earlier version from the update entity
* Then the app runs it
* And a service only the newer version had is dropped from the override

**Scenario: a container name in use**
* Given a container outside the app holds the app's fixed container name (`docker run --name bluetooth-to-speaker ...`)
* When I install or update the app
* Then it is refused before any change, and the error names the container and its image
* When I remove that container and update again
* Then the update goes ahead

**Scenario: image updates of an own app**
* Given a managed compose project with an older image tag
* Then the update keeps the tag shape (no `latest`), and databases are not updated with it

## 8. Requirements

**Scenario: required app starts first**
* Given app A requires app B, both stopped
* When I start A
* Then B starts first, and A's card shows "waiting for B"

**Scenario: optional required app**
* Given Mosquitto installed and stopped, and Bluetooth to HDMI-CEC stopped
* When I start Bluetooth to HDMI-CEC
* Then Mosquitto starts first
* Given Mosquitto is not installed
* Then Bluetooth to HDMI-CEC starts alone

**Scenario: stop or remove a required app**
* When I stop or remove an app others require
* Then I am warned which apps need it

## 9. App entities

**Scenario: values and commands**
* Given an app with sensors, a switch, a number and a button
* Then the values update at the poll interval
* When I press the button or set the number
* Then the app gets the request, and the values refresh at once
* When I send a second command right after
* Then its value shows at once too

**Scenario: app stopped and started**
* When I stop the app
* Then its entities are unavailable
* When I start it
* Then they show values within seconds, also when the app takes a moment to listen, not after the interval

**Scenario: MQTT devices of an app** ★
* Given Bluetooth to HDMI-CEC installed, with the MQTT integration
* Then its MQTT gateway devices show "connected via" the app's device, and its TVs stay connected via the gateways
* And the app's device page lists them as connected devices
* And the app card shows "{n} entities", and the link opens the entities page with the entities of the app and these devices
* When Home Assistant restarts
* Then the links stay

**Scenario: admin only**
* Given an entity with `admin: true`
* When a non-admin user presses it
* Then it is refused

**Scenario: ports an app may call**
* Given a store app whose entity calls a port it publishes only for UDP
* Then the install asks for host access for that port

## 10. Images & volumes and clean-up ★

**Scenario: lists**
* When I open Images & volumes
* Then images, volumes and networks show with sizes and the apps using them

**Scenario: clean-up**
* When I tick stopped containers and unused volumes and clean up
* Then volumes of the removed containers stay
* And a toast sums up the space freed

**Scenario: refresh during a clean-up**
* Given a clean-up is running
* When I refresh the browser
* Then the lists show at once, marked as cleaning up, and update when it ends

## 11. Uninstall

**Scenario: the Remove dialog** ★
* When I open Remove… of a store app
* Then no folder is named, and Remove is not red
* When I turn on "Also delete the app folder and its data"
* Then both folders are named, and Remove is red

**Scenario: remove an app**
* When I remove a store app without its data
* Then its containers go, and its files and data folder stay
* And installing it again says it reuses the earlier install, with its passwords
* When I remove it with its data
* Then the data folder goes too, but never a folder outside the data folder
* And Home Assistant's own app can't be removed

## 12. Launcher card

**Scenario: open apps**
* Given the Docker Apps card on a dashboard
* Then it lists the apps with the launcher on
* When I tap one
* Then its web UI opens

## 13. Store repository workflow (`rosenkolev/docker-apps-store`)

Run `pytest .github` in the store repository; on GitHub, run the **Store** workflow on demand.

**Scenario: follow a release**
* Given an app in `auto_updated_apps.json` and a newer `vX.Y.Z` tag of its repository, also one whose release is only a draft
* When the daily run starts
* Then the app's image gets the tag, its `version` follows, and its `revision` goes up by one

**Scenario: images released together**
* Given Immich with `follow: [immich-machine-learning]`
* When a new Immich release comes
* Then the server, machine learning and machine learning `-rknn` images get the same version, each keeping its form
* Given one of them is not published yet
* Then none of them change until it is

**Scenario: stay on the major version**
* Given `same_major: true` and a new major release
* Then the app stays on its major version, and takes the newest release of it

**Scenario: a change on main**
* When I push a compose change of an app (an image, a default, a service)
* Then the workflow raises its `revision` and commits
* When the change is only a comment, or I raised the `revision` myself
* Then it raises nothing
* When the main image changed
* Then `version` becomes that image's version (`2.1.5-alpine` gives `2.1.5`)

**Scenario: a run that failed**
* Given a change on main whose workflow run failed, or whose push was refused
* When the next run starts
* Then it raises the revision of that change too

**Scenario: a registry is down**
* Given one auto-updated app whose release or registry can't be read
* When the daily run starts
* Then the other apps are still updated, and the run shows a warning for that app

**Scenario: checks**
* Given an app without `version` or `revision`, or a `follow` image no service uses
* Then the workflow fails and names it
