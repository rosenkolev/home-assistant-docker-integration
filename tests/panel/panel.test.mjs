// Tests of the Apps panel. Each opens the panel anew, uses it, and checks what it shows
// and what it asks Home Assistant to do. The data is in fake-home-assistant.mjs.
import { equal, excludes, includes, isLocked, openPanel, run, shown, test, textOf } from "./runner.mjs";
// cspell:ignore Инсталирани

// --- installed apps ---

test("Apps: every card shows the status of its app", async () => {
  const page = await openPanel({ busy: true });
  const status = (name) => textOf(page.card(name).querySelector(".row > app-chip"));
  equal(status("Nextcloud"), "Unhealthy");
  equal(status("My <b>own</b> app"), "Partly failed");
  equal(status("Jobs"), "Scheduled");
  equal(status("Home Assistant"), "Running");
  equal(status("Old"), "Stopped");
  equal(status("Looping"), "Restarting");
  equal(status("Slow start"), "Starting");
  equal(status("New"), "Installing…");
  equal(status("Waiting"), "Waiting for db");
});

test("Apps: a failed container shows why it stopped", async () => {
  const page = await openPanel();
  includes(page.text({ card: "My <b>own</b> app" }), "broken stopped with exit code 1", "no <config> found");
});

test("Apps: a card unfolds its containers", async () => {
  const page = await openPanel();
  excludes(page.text({ card: "Nextcloud" }), "3 restarts");
  await page.click("3 containers", { card: "Nextcloud" });
  includes(page.text({ card: "Nextcloud" }), "3 restarts", "2.0 required", "Your version · store has 15.4", "8.0 upstream");
});

test("Apps: search", async () => {
  const page = await openPanel();
  await page.fill("Search apps", "next");
  includes(page.text(), "Nextcloud");
  excludes(page.text(), "Frigate");
  await page.fill("Search apps", "nothing like this");
  includes(page.text(), "No apps");
});

test("Apps: read-only mode has no buttons that change something", async () => {
  const page = await openPanel({ readOnly: true });
  includes(page.text(), "Read-only mode");
  for (const label of ["Restart", "Stop", "Start", "More", "Update", "Skip", "Run clean now", "Schedule…"]) {
    equal(page.buttons(label).length, 0, `buttons "${label}"`);
  }
});

test("Apps: a load that fails shows the error", async () => {
  const page = await openPanel({ loadError: "Docker <is> away" });
  includes(page.text(), "Docker <is> away");
});

test("Apps: start, stop and restart", async () => {
  const page = await openPanel();
  await page.click("Start", { card: "Old" });
  await page.click("Restart", { card: "Frigate" });
  await page.click("Stop", { card: "Skipped" });
  includes(page.text(), "Stop Skipped?", "Required by nextcloud: they may stop working.");
  await page.click("Stop");
  equal(page.fake.calls, [
    ["app/action", { app: "old", action: "start" }],
    ["app/action", { app: "frigate", action: "restart" }],
    ["app/action", { app: "skipped", action: "stop" }],
  ]);
  equal(page.buttons("Stop", { card: "Home Assistant" }).length, 0, "Stop buttons of Home Assistant itself");
});

test("Apps: recreate", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Recreate");
  await page.click("Recreate");
  equal(page.fake.calls, [["docker_apps.recreate", { app: "nextcloud", pull: false }]]);
});

test("Settings: the switches are saved together", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Settings…");
  await page.toggle("Check for updates");
  await page.toggle("Show in app launcher");
  equal(page.fake.calls, [], "calls before Save");
  await page.click("Save");
  equal(page.fake.calls, [["docker_apps.manage", { app: "nextcloud", managed: false, launcher: false }]]);
});

const canSave = (page) => !isLocked(page.buttons("Save")[0]);

test("Settings: Save needs a change", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Settings…");
  includes(page.text(), "General", "Services · 4", "web example/web The web app Port 80 Web UI always on");
  for (const name of ["Check for updates", "ml"]) {
    equal(canSave(page), false, `can save before ${name}`);
    await page.toggle(name);
    equal(canSave(page), true, `can save after ${name}`);
    await page.toggle(name);
  }
  equal(canSave(page), false, "can save when all is as before");
  excludes(page.text(), "change");
});

test("Apps: the keyboard moves in the app menu and back to its button", async () => {
  const page = await openPanel();
  await page.click("More", { card: "Nextcloud" });
  equal(textOf(page.focused), "About…", "focus in the open menu");
  await page.key("ArrowUp");
  equal(textOf(page.focused), "Remove…", "focus after ArrowUp");
  await page.key("ArrowDown");
  equal(textOf(page.focused), "About…", "focus after ArrowDown");
  await page.key("Escape");
  equal(page.focused.title, "More", "focus after Escape");
  equal(page.buttons("About…").length, 0, "open menus");
});

test("Apps: a click elsewhere closes the app menu", async () => {
  const page = await openPanel();
  await page.click("More", { card: "Nextcloud" });
  page.window.document.body.click();
  await page.settle();
  equal(page.buttons("About…").length, 0, "open menus");
});

// --- jobs ---

test("Jobs: a card shows when they run and how the last run went", async () => {
  const page = await openPanel();
  includes(page.text({ card: "Jobs" }), "Mon, Fri at 03:00", "Failed (2)", "disk full", "On a schedule", "On demand", "Not run yet");
});

test("Jobs: run now and schedule", async () => {
  const page = await openPanel();
  await page.click("Run clean now");
  await page.click("Schedule…");
  equal(page.fake.calls, [
    ["docker_apps.run_job", { app: "jobs", service: "clean" }],
    ["docker_apps.schedule_job", { app: "jobs", service: "clean" }],
  ]);
  equal(page.fake.messages, ["clean done in 1 min", "clean runs on a schedule now. Change it in its automation."]);
});

// --- updates ---

test("Updates: what the cards say", async () => {
  const page = await openPanel();
  includes(page.text({ card: "Nextcloud" }), "Update available: 2.0", "2 services change");
  includes(page.text({ card: "Package" }), "New revision of 1.0", "No new images, only the app's settings change");
  includes(page.text({ card: "Offline" }), "Update check failed: 404 not found");
  excludes(page.text({ card: "Skipped" }), "Update available");
});

test("Updates: the dialog says what changes, then installs", async () => {
  const page = await openPanel();
  await page.click("Update", { card: "Nextcloud" });
  includes(page.text(), "Update Nextcloud", "Big news", "Your version · store has 15.4", "Stays as it is", "paperless require this app");
  await page.click("Update");
  equal(page.fake.calls, [["update.install", { entity_id: "update.nextcloud" }]]);
});

test("Updates: Cancel changes nothing", async () => {
  const page = await openPanel();
  await page.click("Update", { card: "Nextcloud" });
  await page.click("Cancel");
  equal(Boolean(page.dialog), false, "dialog open");
  equal(page.fake.calls, []);
});

test("Updates: skip a version", async () => {
  const page = await openPanel();
  await page.click("Skip", { card: "Nextcloud" });
  equal(page.fake.calls, [["update.skip", { entity_id: "update.nextcloud" }]]);
  equal(page.fake.messages, ["Nextcloud 2.0 skipped"]);
});

test("Updates: one that asks for more access waits for the user", async () => {
  const page = await openPanel();
  await page.click("Allow and update", { card: "Frigate" });
  includes(page.text(), "Allow Frigate more access?", "Device /dev/ttyUSB0");
  await page.click("Allow and update");
  equal(page.fake.calls, [
    ["docker_apps.manage", { app: "frigate", allow_host_access: true, allowed_access: ["Device /dev/ttyUSB0"] }],
    ["update.install", { entity_id: "update.frigate" }],
  ]);
});

test("Updates: one service of an own app", async () => {
  const page = await openPanel();
  await page.click("3 containers", { card: "My <b>own</b> app" });
  await page.click("Skip 17 of db");
  await page.click("Update db to 17");
  await page.click("Update");
  await page.click("Not tracked"); // the first one is db
  equal(page.fake.calls, [
    ["docker_apps.skip_update", { app: "custom", services: ["db"] }],
    ["docker_apps.update_services", { app: "custom", services: ["db"], tag: "17" }],
    ["docker_apps.manage", { app: "custom", managed: true, services: ["web", "db"] }],
  ]);
});

test("Updates: roll back", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Roll back…");
  await page.fill("Version", "0.8");
  await page.click("Roll back");
  equal(page.fake.calls, [["update.install", { entity_id: "update.nextcloud", version: "0.8" }]]);
});

test("Updates: the settings of an own app", async () => {
  const page = await openPanel();
  await page.menu("My <b>own</b> app", "Update rules…");
  await page.fill("Upstream compose URL (optional)", "https://example.com/{version}");
  await page.toggle("Allow database minor updates");
  await page.fill("Ignore tags matching (regular expression)", "rc");
  await page.click("Save");
  const settings = { upstream: "https://example.com/{version}", allow_db_minor: true, include: "^v", exclude: "rc" };
  equal(page.fake.calls, [["docker_apps.manage", { app: "custom", managed: true, ...settings }]]);
});

// --- logs ---

test("Logs: follow one container at a time, without color codes", async () => {
  const page = await openPanel();
  await page.click("Logs", { card: "Nextcloud" });
  includes(page.text(), "Red line of web");
  await page.fill("web", "db"); // the list of containers
  includes(page.text(), "Red line of db");
  equal(page.fake.logs, ["db"], "followed containers");
  await page.click("Copy");
  equal(page.fake.copied, ["Red line of db\n"]);
  await page.click("Close");
  equal(page.fake.logs, [], "followed containers");
});

test("Logs: a long log keeps its newest lines and its end in view", async () => {
  const page = await openPanel();
  await page.click("Logs", { card: "Nextcloud" });
  for (let i = 0; i < 520; i += 1) page.fake.showLog({ lines: Array.from({ length: 10 }, (_, j) => `line ${i * 10 + j}`) });
  const { output } = page.panel.renderRoot.querySelector("logs-dialog");
  const lines = output.textContent.trim().split("\n");
  equal(lines.length <= 5000, true, "at most 5000 lines");
  equal(lines.at(-1), "line 5199", "last line");
  equal(output.scrollHeight - output.scrollTop - output.clientHeight < 5, true, "end in view");
});

// --- settings of an app ---

test("About: what the store and the app say", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "About…");
  includes(page.text(), "Keeps files", "Change the password");
  includes(page.text(), "Exposed ports 80 443", "Access to the host, allowed on install Devices /dev/dri");
  includes(page.text(), "The web app", "Needed by web");
});

test("About: the requirements and their state, only to read", async () => {
  const page = await openPanel({ missing: ["/dev/ttyUSB0"], ignored: ["/dev/ttyUSB0"] });
  await page.menu("Nextcloud", "About…");
  includes(page.text(), "mosquitto App installed", "redis App · optional not installed", "nas:5432 Port answers", "MQTT Integration");
  includes(page.text(), "/dev/ttyUSB0 Device Ignored on install: the app starts without it. not found");
  equal(page.buttons("Save").length, 0, "Save buttons");
});

// --- the design agreement (docs/DESIGN.md) ---

const TEXT_SIZES = { 20: 26, 16: 22, 14: 20, 13: 18, 12: 16 }; // size: line height
const ACCESS = ["Capability CHOWN", "Device /dev/dri", "Device rules (device_cgroup_rules)"];

const elements = (root) => [...shown(root)].filter((node) => node.nodeType === 1 && node.getClientRects().length);
// the lines of text in an element: their boxes, as the browser draws them
const lines = (root) =>
  [...shown(root)]
    .filter((node) => node.nodeType === 3 && node.data.trim())
    .map((node) => {
      const range = node.ownerDocument.createRange();
      range.selectNodeContents(node);
      return { node, box: range.getClientRects()[0] };
    })
    .filter(({ box }) => box?.height);
const middle = (box) => (box.top + box.bottom) / 2;
const round = (value) => Math.round(value);

// opens each app dialog and looks at it
async function inEachDialog(look) {
  const own = "My <b>own</b> app";
  for (const [app, item] of [
    ["Nextcloud", "About…"],
    ["Nextcloud", "Settings…"],
    ["Nextcloud", "Variables & Passwords…"],
    ["Nextcloud", "Folders & volumes…"],
    [own, "Update rules…"],
  ]) {
    const page = await openPanel();
    await page.menu(app, item);
    look(page, item);
  }
  look(await openInstall({ missing: ["/dev/ttyUSB0"], install: { access: ACCESS } }), "Install");
}

test("Design: only the text sizes of the agreement, with their line heights", async () => {
  await inEachDialog((page, dialog) => {
    for (const { node } of lines(page.dialog)) {
      const { fontSize, lineHeight } = page.window.getComputedStyle(node.parentElement || node.getRootNode().host);
      const what = `${dialog}: "${node.data.trim().slice(0, 30)}"`;
      equal(round(parseFloat(lineHeight)), TEXT_SIZES[parseFloat(fontSize)], `${what}, line height of ${fontSize}`);
    }
  });
});

test("Design: notes and sections are the same block, 8 px apart", async () => {
  await inEachDialog((page, dialog) => {
    const blocks = elements(page.dialog)
      .filter((e) => e.classList.contains("block"))
      .map((e) => ({ box: e.getBoundingClientRect(), title: lines(e.querySelector(".heading"))[0] }));
    blocks.sort((a, b) => a.box.top - b.box.top);
    equal(blocks.length > 0, true, `${dialog}: has blocks`);
    equal(new Set(blocks.map(({ title }) => round(title.box.left))).size, 1, `${dialog}: left edges of the headings`);
    const gaps = blocks.slice(1).map(({ box }, i) => round(box.top - blocks[i].box.bottom));
    // a message without a heading can stand between two blocks
    equal(gaps.filter((gap) => gap !== 8 && gap < 50), [], `${dialog}: gaps between blocks`);
  });
});

test("Design: the first line is 4 px below every heading", async () => {
  await inEachDialog((page, dialog) => {
    for (const block of elements(page.dialog).filter((e) => e.classList.contains("block"))) {
      const [heading, first] = [lines(block.querySelector(".heading"))[0], lines(block.querySelector(".content"))[0]];
      // from middle to middle, less half of each line
      const small = page.window.getComputedStyle(first.node.parentElement).lineHeight === "18px";
      const gap = middle(first.box) - middle(heading.box) - 10 - (small ? 9 : 10);
      equal(Math.abs(gap - 4) <= 1, true, `${dialog}: ${heading.node.data} is followed after ${gap} px, 4 px`);
    }
  });
});

test("Design: the lines in a note are 4 px apart", async () => {
  const page = await openInstall({ install: { access: ACCESS } });
  const rows = (note, name) => {
    const block = elements(page.dialog).find((e) => e.classList.contains("block") && textOf(e.querySelector(".heading")) === note);
    return elements(block)
      .filter((e) => e.matches(name))
      .map((e) => e.getBoundingClientRect());
  };
  for (const [note, name, count] of [["Requirements", ".item", 5], ["Access to the host", "dt", 3]]) {
    const boxes = rows(note, name);
    equal(boxes.length, count, `lines in ${note}`);
    equal(boxes.slice(1).map((box, i) => round(box.top - boxes[i].bottom)), Array(count - 1).fill(4), `between the lines in ${note}`);
    equal(boxes.slice(0, -1).map((box) => round(box.height)), Array(count - 1).fill(20), `heights of the lines in ${note}`);
  }
});

test("Design: a title and its subtitle touch, on the app card and in the dialogs", async () => {
  const page = await openPanel();
  const gapOf = (title, subtitle) => round(subtitle.getBoundingClientRect().top - title.getBoundingClientRect().bottom);
  const look = (root, name) => {
    const title = elements(root).find((e) => e.matches(name));
    const { fontSize, lineHeight } = page.window.getComputedStyle(title);
    return { fontSize, lineHeight, gap: gapOf(title, title.nextElementSibling) };
  };
  const card = look(page.card("Nextcloud"), ".row .name");
  equal(card, { fontSize: "16px", lineHeight: "22px", gap: 0 }, "app card");
  await page.menu("Nextcloud", "Settings…");
  equal(look(page.dialog, ".head.small .title"), card, "a dialog, the same as the card");
  await page.click("Cancel");
  await page.menu("Nextcloud", "About…");
  equal(look(page.dialog, ".head .grow .title"), { fontSize: "20px", lineHeight: "26px", gap: 0 }, "About");
});

// the components that follow the agreement
const AGREED = ["app-chip", "app-banner", "dialog-section", "item-row", "labeled-field", "requirement-list", "form-fields", "service-list", "service-settings",
  "modal-dialog", "app-head", "about-dialog", "settings-dialog", "environment-dialog", "volumes-dialog", "update-rules-dialog", "install-dialog"];

// a checkout on Windows can have other line endings
const panelCode = async () => (await (await fetch("/www/docker-apps-panel.js")).text()).replaceAll("\r\n", "\n");

test("Design: the dialogs take their text sizes from the agreement, not from their own CSS", async () => {
  const code = await panelCode();
  const parts = code.split(/\n(?:component|dialog)\(\{\n {2}id: "/).slice(1).map((part) => [part.slice(0, part.indexOf('"')), part]);
  for (const id of AGREED) {
    const part = parts.find(([name]) => name === id);
    equal(Boolean(part), true, `component ${id} exists`);
    equal(part[1].match(/(?:font-size|line-height): [\d.]+(?:px)?/g) || [], [], `sizes in the CSS of ${id}`);
  }
});

test("Design: the spaces in the CSS of the dialogs are those of the agreement", async () => {
  const code = await panelCode();
  const shared = ["CODE", "BLOCK", "DIALOG"].map((name) => [name, code.match(new RegExp(`\\nconst ${name} = \`[^]*?\`;`))[0]]);
  const own = code
    .split(/\n(?:component|dialog)\(\{\n {2}id: "/)
    .slice(1)
    .map((part) => [part.slice(0, part.indexOf('"')), part.slice(0, part.indexOf("\n});"))])
    .filter(([name]) => AGREED.includes(name));
  for (const [name, part] of [...shared, ...own]) {
    const spaces = part.match(/\b(?:margin|padding|gap)[a-z-]*: [^;]+;/g) || [];
    equal(spaces.filter((css) => (css.match(/\d+(?=px)/g) || []).some((px) => ![0, 4, 8, 12, 16].includes(Number(px)))), [], `spaces in ${name}`);
  }
});

test("Variables & Passwords: change, copy, reset, remove and add variables", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Variables & Passwords…");
  includes(page.text(), "Password of the database DB_PASSWORD", "TZ your value", "MINE added by you", "When you save");
  equal(page.field("DB_PASSWORD").type, "password", "a secret");
  await page.click("Show");
  equal(page.field("DB_PASSWORD").type, "text", "a secret after Show");
  await page.click("Copy", { at: 1 }); // of DB_PASSWORD
  equal(page.fake.copied, ["secret"]);
  await page.fill("DB_PASSWORD", "new");
  await page.click("Reset to the app's value"); // of TZ
  equal(page.field("TZ").value, "Europe/Sofia", "TZ after the reset");
  await page.click("Remove"); // of MINE
  await page.click("Add variable");
  await page.fill("NAME", "1bad");
  await page.click("Save");
  equal(page.fake.calls, [], "calls with a bad name");
  await page.fill("NAME", "GOOD");
  await page.fill("value", "yes");
  includes(page.text(), "4 changes");
  await page.click("Save");
  const change = { variables: { DB_PASSWORD: "new", GOOD: "yes" }, remove: ["TZ", "MINE"] };
  equal(page.fake.calls, [["docker_apps.set_environment", { app: "nextcloud", service: "web", ...change }]]);
});

test("Variables & Passwords: Save needs a change", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Variables & Passwords…");
  equal(canSave(page), false, "can save at first");
  await page.fill("MINE", "2");
  equal(canSave(page), true, "can save a new value");
  await page.fill("MINE", "1");
  await page.click("Add variable");
  equal(canSave(page), false, "can save the old value and an empty variable");
});

test("Saving: one that fails keeps the dialog and what was typed", async () => {
  const page = await openPanel({ callError: "No space left" });
  await page.menu("Nextcloud", "Variables & Passwords…");
  await page.fill("MINE", "2");
  await page.click("Save");
  equal(page.fake.messages, ["No space left"]);
  equal(page.field("MINE").value, "2", "the typed value");
  equal(isLocked(page.field("MINE")), false, "field locked");
});

test("Saving: the dialog can't be changed or closed meanwhile", async () => {
  const page = await openPanel({ slowCalls: 2000 });
  await page.menu("Nextcloud", "Variables & Passwords…");
  await page.fill("MINE", "2");
  await page.click("Save");
  includes(page.text(), "Saving…");
  equal(isLocked(page.field("MINE")), true, "field locked");
  equal(isLocked(page.buttons("Close")[0]), true, "Close locked");
  // what a browser does on Escape
  const closes = page.dialog.dispatchEvent(new page.window.Event("cancel", { cancelable: true }));
  equal(closes, false, "Escape closes the dialog");
  await page.until(() => !page.dialog, "the dialog to close");
  equal(page.fake.messages, ["Nextcloud variables saved"]);
});

const FOLDER = "Folder on the host or Docker volume";
const PATH = "Path in the app";

test("Folders & volumes: remove one, add one from the suggestions", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Folders & volumes…");
  includes(page.text(), "The app can read and change your Home Assistant configuration");
  equal(canSave(page), false, "can save without a change");
  await page.click("Remove"); // of /srv/ha: the app's own folder has a lock instead
  await page.fill(FOLDER, "med");
  await page.click("/srv/media as /media");
  equal(page.field(PATH).value, "/mnt/media", "suggested path");
  await page.toggle("Read-only");
  await page.click("Add");
  await page.click("Save");
  const folders = [
    { source: "/srv/data/files", target: "/data", read_only: false },
    { source: "/srv/media", target: "/mnt/media", read_only: true },
  ];
  equal(page.fake.calls, [["docker_apps.set_volumes", { app: "nextcloud", service: "web", volumes: folders }]]);
});

test("Folders & volumes: one removed and added again is no change", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Folders & volumes…");
  await page.click("Remove"); // of /srv/ha
  equal(canSave(page), true, "can save without the folder");
  await page.fill(FOLDER, "/srv/ha");
  await page.fill(PATH, "/ha");
  await page.toggle("Read-only");
  await page.click("Add");
  equal(canSave(page), false, "can save the same folders");
});

test("Folders & volumes: the rows look like those of the services", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Folders & volumes…");
  includes(page.text(), "Folders · 2 /srv/data/files /data in the app from app", "/srv/ha /ha in the app, read-only Remove");
});

test("Folders & volumes: what can't be added", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Folders & volumes…");
  await page.click("Add");
  await page.fill(FOLDER, "/srv/new");
  await page.fill(PATH, "/data");
  await page.click("Add");
  await page.fill(PATH, "relative");
  await page.click("Add");
  equal(page.fake.messages, [
    "Choose a folder or a volume.",
    "/data is already used in this app.",
    "The path in the app must start with / and can't be / itself.",
  ]);
});

test("Folders & volumes: Save warns once about a folder that was not added", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Folders & volumes…");
  await page.fill(FOLDER, "/srv/new");
  await page.click("Save");
  includes(page.text(), "/srv/new is filled in but not added");
  await page.click("Save");
  equal(Boolean(page.dialog), false, "dialog open");
  equal(page.fake.calls, []);
});

test("Settings: the services are shown also when none is optional", async () => {
  const page = await openPanel({ noOptional: true });
  await page.menu("Nextcloud", "Settings…");
  includes(page.text(), "Services · 1", "web example/web The web app");
  excludes(page.text(), "always on");
  excludes(page.text(), "Turning a service off");
  await page.toggle("Show in app launcher");
  await page.click("Save");
  equal(page.fake.calls, [["docker_apps.manage", { app: "nextcloud", launcher: false }]]);
});

test("Settings: one turned on asks for its settings, a needed one turned off asks first", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Settings…");
  await page.toggle("ml");
  await page.click("Save");
  equal(page.field("Model").classList.contains("invalid"), true, "the empty required field is marked");
  await page.fill("Model", "large");
  await page.toggle("cache");
  await page.click("Save");
  includes(page.text(), "cache is needed by web. Turn it off anyway?");
  equal(page.fake.calls, [], "calls before the answer");
  await page.click("Yes");
  const chosen = { services: { cache: false, ml: true }, values: { MODEL: "large" } };
  equal(page.fake.calls, [["docker_apps.set_services", { app: "nextcloud", ...chosen }]]);
});

test("Settings: another choice closes the question", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Settings…");
  await page.toggle("cache");
  await page.click("Save");
  includes(page.text(), "Turn it off anyway?");
  await page.toggle("cache");
  excludes(page.text(), "Turn it off anyway?");
});

const GPU_ACCESS = ["GPU"];

test("Settings: another variant of a service", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Settings…");
  includes(page.text(), "vision example/vision:1 Finds faces");
  equal([...page.field("Variant of vision").options].map((o) => o.text), ["default", "cuda · for this host"], "variants");
  excludes(page.text(), "Graphics card", "vision-cuda");
  equal(canSave(page), false, "can save the one that runs");
  await page.fill("Variant of vision", "cuda");
  includes(page.text(), "vision example/vision:1-cuda Finds faces On the graphics card", "Graphics card GPU", "1 change", "takes the place of the one that runs");
  await page.fill("Graphics card", "1");
  await page.click("Save");
  equal(page.fake.calls, [["docker_apps.set_services", { app: "nextcloud", services: {}, variants: { vision: "cuda" }, values: { GPU: "1" } }]]);
});

test("Settings: a variant chosen back is no change", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Settings…");
  await page.fill("Variant of vision", "cuda");
  await page.fill("Variant of vision", "default");
  equal(canSave(page), false, "can save");
  excludes(page.text(), "Graphics card");
});

test("Settings: a service with variants that is turned off and on", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Settings…");
  await page.toggle("vision");
  excludes(page.text(), "Variant");
  await page.click("Save");
  equal(page.fake.calls, [["docker_apps.set_services", { app: "nextcloud", services: { vision: false } }]]);
});

test("Settings: the access a variant adds has to be allowed", async () => {
  const page = await openPanel({ gpuAccess: GPU_ACCESS });
  await page.menu("Nextcloud", "Settings…");
  excludes(page.text(), "Access to the host");
  await page.fill("Variant of vision", "cuda");
  includes(page.text(), "Access to the host", "Only this variant needs it: cuda");
  equal(canSave(page), false, "can save before it is allowed");
  await page.toggle("I trust this app with this access");
  await page.click("Save");
  const { allow_host_access: allowed, allowed_access: shown } = page.fake.calls[0][1];
  equal([allowed, shown], [true, GPU_ACCESS]);
});

test("Settings: a variant for other hardware warns", async () => {
  const page = await openPanel({ noGpu: true });
  await page.menu("Nextcloud", "Settings…");
  excludes(page.text(), "Not for this host");
  await page.fill("Variant of vision", "cuda");
  includes(page.text(), "Not for this host", "The cuda variant of vision is for gpu:nvidia , which this host doesn't have. It may not start.");
});

test("About: the variant that runs", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "About…");
  includes(page.text(), "vision example/vision:1 Finds faces On Variant: default");
});

test("Remove: the folders are named only when they are deleted", async () => {
  const page = await openPanel();
  await page.menu("Nextcloud", "Remove…");
  excludes(page.text(), "These folders are deleted");
  await page.toggle("Also delete the app folder and its data");
  includes(page.text(), "These folders are deleted", "/srv/apps/nextcloud", "/srv/data/nextcloud");
  await page.click("Remove");
  equal(page.fake.calls, [["docker_apps.uninstall", { app: "nextcloud", remove_data: true }]]);
});

test("Remove: an own app keeps its files", async () => {
  const page = await openPanel();
  await page.menu("Skipped", "Remove…");
  includes(page.text(), "The compose files and volumes stay");
  await page.click("Remove");
  equal(page.fake.calls, [["docker_apps.uninstall", { app: "skipped", remove_data: false }]]);
});

// --- app store ---

async function openStore(options) {
  const page = await openPanel(options);
  await page.click("App store");
  return page;
}

test("Store: the cards say whether an app can be installed", async () => {
  const page = await openStore();
  includes(page.text(), "Mine: git failed");
  equal(page.buttons("Install", { card: "Wiki" }).length, 1, "Install buttons of Wiki");
  includes(page.text({ card: "Nextcloud" }), "Installed");
  includes(page.text({ card: "Loading app" }), "Installing…");
  includes(page.text({ card: "Arm only" }), "Not for amd64");
});

test("Store: search and filters", async () => {
  const page = await openStore();
  await page.fill("Search 70 apps", "wiki");
  excludes(page.text(), "Nextcloud");
  await page.fill("Search 70 apps", "");
  await page.fill("All app stores", "mine");
  excludes(page.text(), "Nextcloud");
  await page.fill("Mine", "");
  await page.fill("All categories", "media");
  excludes(page.text(), "Wiki");
  await page.click("Installed 1");
  includes(page.text(), "Nextcloud");
  excludes(page.text(), "More 1");
});

test("Store: a long list shows more on request", async () => {
  const page = await openStore();
  excludes(page.text(), "More 65");
  await page.click("Show more (10 left)");
  includes(page.text(), "More 65");
});

test("Store: without a repository it says how to add one", async () => {
  const page = await openStore({ empty: true });
  includes(page.text(), "No app stores yet.", "Add app store");
});

// --- install ---

async function openInstall(options) {
  const page = await openStore(options);
  await page.click("Install", { card: "Wiki" });
  return page;
}

const canInstall = (page) => !isLocked(page.buttons("Install")[0]);

test("Install: with the values, services and jobs the user chose", async () => {
  const page = await openInstall();
  includes(page.text(), "Wiki Write together Version 1.0 Tools Wiki team Mine Website Source code App store Notes for a team");
  includes(page.text(), "The web app", "Exposed ports 8080 Web UI", "Log in as admin", "Passwords and secrets are generated.");
  await page.click("Install");
  equal(page.fake.calls, [], "calls without the required mail");
  await page.fill("Mail", "me@example.com");
  await page.toggle("ml");
  await page.fill("Model", "large");
  await page.toggle("Run backup on its schedule: Every 2 h");
  await page.click("Install");
  const install = {
    store_app: "wiki",
    name: "wiki",
    values: { APP_PORT: "8080", TITLE: "My wiki", MAIL: "me@example.com", MODEL: "large", GPU: "0" },
    services: { cache: true, ml: true, vision: true },
    variants: { vision: "cuda" },
    schedules: ["backup"],
    use_existing_data: false,
    allow_host_access: false,
    allowed_access: [],
    ignore_requirements: false,
  };
  equal(page.fake.calls, [["docker_apps.install", install]]);
  equal(page.fake.messages, ["Wiki installed"]);
  includes(page.text(), "Nextcloud", "containers"); // back on the installed apps
});

test("Install: the access of the chosen variant has to be allowed", async () => {
  const page = await openInstall({ gpuAccess: GPU_ACCESS });
  await page.fill("Mail", "me@example.com");
  includes(page.text(), "Access to the host");
  equal(canInstall(page), false, "can install before it is allowed");
  await page.toggle("I trust this app with this access");
  equal(canInstall(page), true, "can install");
  // the other one needs none; back again it is asked again
  await page.fill("Variant of vision", "default");
  excludes(page.text(), "Access to the host");
  equal(canInstall(page), true, "can install the default");
  await page.fill("Variant of vision", "cuda");
  equal(canInstall(page), false, "can install after a change");
});

test("Install: a missing requirement blocks it until the user installs anyway", async () => {
  const page = await openInstall({ missing: ["/dev/ttyUSB0"] });
  includes(page.text(), "/dev/ttyUSB0 Device not found", "Install anyway.");
  equal(canInstall(page), false, "can install");
  await page.toggle("Install anyway. The app may not work until all is there.");
  equal(canInstall(page), true, "can install anyway");
  await page.fill("Mail", "me@example.com");
  await page.click("Install");
  equal(page.fake.calls[0][1].ignore_requirements, true, "ignore_requirements");
});

test("Install: another name looks at its requirements again", async () => {
  const page = await openInstall({ missingAs: { notes: ["nas:5432"] } });
  equal(canInstall(page), true, "can install");
  await page.fill("Name (compose project)", "notes");
  await page.until(() => page.text().includes("Install anyway."), "the missing port");
  includes(page.text(), "nas:5432 Port doesn't answer");
  equal(canInstall(page), false, "can install with this name");
});

test("Install: a required app that is stopped says so", async () => {
  const page = await openInstall({ stopped: ["mosquitto"] });
  includes(page.text(), "mosquitto App stopped", "Install anyway.");
  equal(canInstall(page), false, "can install");
});

test("Install: no empty part when all variables are those of a service", async () => {
  const page = await openInstall({ serviceVariables: true });
  excludes(page.text(), "Variables & Passwords");
  await page.toggle("ml");
  includes(page.text(), "Model * MODEL");
});

test("Install: a missing optional app and MQTT don't block it", async () => {
  const page = await openInstall();
  includes(page.text(), "redis App · optional not installed", "not set up");
  excludes(page.text(), "Install anyway");
  equal(canInstall(page), true, "can install");
});

test("Install: the fields of the app come last and look like its settings", async () => {
  const page = await openInstall();
  const text = page.text();
  equal(text.indexOf("Variables & Passwords") > text.indexOf("Exposed ports"), true, "Variables & Passwords below the notes");
  includes(text, "Variables & Passwords Title * TITLE Mail * MAIL");
});

test("Update rules: Save needs a change", async () => {
  const page = await openPanel();
  await page.menu("My <b>own</b> app", "Update rules…");
  equal(canSave(page), false, "can save at first");
  await page.toggle("Allow database minor updates");
  includes(page.text(), "1 change");
  equal(canSave(page), true, "can save a change");
});

test("Install: a long description folds", async () => {
  const page = await openInstall({ description: "A long text about notes. ".repeat(200) });
  await page.click("Show more");
  const head = page.panel.renderRoot.querySelector("install-dialog").renderRoot.querySelector("app-head");
  const description = head.renderRoot.querySelector(".description");
  equal(description.clientHeight, description.scrollHeight, "height of the open description");
  await page.click("Show less");
  equal(page.buttons("Show more").length, 1, "Show more buttons");
});

test("Install: a free port is filled in for a taken one", async () => {
  const page = await openInstall({ takenPorts: [8080] });
  includes(page.text(), "Port 8080 is taken, so the free port 8081 is filled in.");
  equal(page.field("Web port").value, "8081", "web port");
  equal(canInstall(page), true, "can install");
});

test("Install: a taken port that the user types has to change", async () => {
  const page = await openInstall({ takenPorts: [9000] });
  await page.fill("Web port", "9000");
  await page.until(() => page.text().includes("Port 9000 is taken."), "the port check");
  equal(canInstall(page), false, "can install");
  await page.click("Use 9001");
  await page.until(() => canInstall(page), "Install to be possible");
  equal(page.field("Web port").value, "9001", "web port");
});

test("Install: a name that can't be used blocks it", async () => {
  const page = await openInstall({ install: { name_error: "An app named `wiki` already exists." } });
  includes(page.text(), "An app named wiki already exists.");
  equal(canInstall(page), false, "can install");
});

test("Install: another port of the app that is in use blocks it", async () => {
  const page = await openInstall({ install: { busy: [1883] } });
  includes(page.text(), "Port 1883 is used by another app or service");
  equal(canInstall(page), false, "can install");
});

test("Install: host access and a folder with files wait for the user", async () => {
  const page = await openInstall({ install: { access: ["Device /dev/dri"], existing_data: "/srv/data/wiki" } });
  includes(page.text(), "Access to the host Devices /dev/dri", "The data folder /srv/data/wiki already has files.");
  await page.toggle("I trust this app with this access");
  equal(canInstall(page), false, "can install with one of two answers");
  await page.toggle("Use the existing files");
  equal(canInstall(page), true, "can install");
});

test("Install: again, with the settings of the earlier install", async () => {
  const page = await openInstall({ install: { reinstall: true, values: { TITLE: "Old title" } } });
  includes(page.text(), "An earlier install of Wiki is in this folder.");
  equal(page.field("Title").value, "Old title", "title");
});

// --- images & volumes ---

test("Images & volumes: the lists", async () => {
  const page = await openPanel();
  await page.click("Images & volumes");
  includes(page.text(), "example/web:1.0 2.8 GB", "in use", "unused", "photos immich local", "bridge – bridge");
});

test("Images & volumes: clean up what the user chose", async () => {
  const page = await openPanel();
  await page.click("Images & volumes");
  await page.click("Clean up…");
  await page.toggle("Dangling images"); // off: it is on at first
  await page.toggle("Also stopped apps");
  await page.toggle("Unused networks");
  await page.click("Remove");
  equal(page.fake.calls, [["docker_apps.prune", { kind: ["containers_apps", "networks"] }]]);
  equal(page.fake.messages, ["Removed 4 items, freed 5.0 MB"]);
});

// --- the panel itself ---

test("Panel: speaks the user's language, also after a change", async () => {
  const page = await openPanel({ language: "bg" });
  includes(page.text(), "Инсталирани");
  page.panel.hass = { ...page.fake.hass, language: "en" };
  await page.settle();
  includes(page.text(), "Installed");
});

test("Panel: a tab opened before shows its data at once", async () => {
  const page = await openStore();
  await page.click("Installed", { at: 0 });
  page.panel.setTab("store");
  await page.panel.updateComplete;
  excludes(page.text(), "Loading…");
});

test("Panel: a slow load is not started again", async () => {
  const page = await openPanel();
  let requests = 0;
  let answer;
  page.fake.hass.connection.sendMessagePromise = () => {
    requests += 1;
    return new Promise((resolve) => (answer = resolve));
  };
  page.panel.load();
  page.panel.poll();
  page.panel.poll();
  equal(requests, 1, "requests while loading");
  answer(page.panel.state);
  await page.settle();
  page.panel.poll();
  equal(requests, 2, "requests after it");
});

// counts how often a component renders from now on
function countRenders(page, id) {
  const { prototype } = page.window.customElements.get(id);
  const { render } = prototype;
  const count = { renders: 0 };
  prototype.render = function counted() {
    count.renders += 1;
    return render.call(this);
  };
  return count;
}

test("Panel: a state change in Home Assistant updates only the menu button", async () => {
  const page = await openPanel();
  const count = countRenders(page, "docker-apps-panel");
  const hass = { ...page.fake.hass };
  page.panel.hass = hass;
  await page.settle();
  equal(count.renders, 0, "renders of the panel");
  equal(page.panel.renderRoot.querySelector("ha-menu-button").hass === hass, true, "the menu button has it");
});

test("Panel: cards render only for new data", async () => {
  const page = await openPanel();
  const count = countRenders(page, "management-card");
  page.panel.renderRoot.querySelector("apps-view").requestUpdate();
  await page.settle();
  equal(count.renders, 0, "renders of the cards");
});

await run();
