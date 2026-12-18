// The Home Assistant the panel talks to in a test. It answers with made-up data and
// notes in `window.fake` what the panel asks it to do. Options of openPanel() change it:
//
//   language: "bg"      the user's language
//   readOnly: true      read-only mode
//   busy: true          two more apps: one is being installed, one waits for another app
//   empty: true         no apps and no stores
//   loadError: "text"   every load fails with this
//   callError: "text"   every action fails with this
//   slowCalls: 800      every action takes this long (ms)
//   takenPorts: [8080]  web ports in use on the host
//   install: {...}      what the check before an install says, see installCheck()

const options = JSON.parse(new URLSearchParams(location.search).get("options") || "{}");
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const fake = {
  panel: null, // the panel, once it is loaded
  hass: null, // what the panel gets from Home Assistant
  calls: [], // the actions: ["docker_apps.manage", { app, ... }]
  messages: [], // the toasts
  copied: [], // the texts put on the clipboard
  logs: [], // the containers whose logs are followed now
  errors: [], // the errors in the page
};
window.fake = fake;
window.addEventListener("error", (ev) => fake.errors.push(ev.message));
window.addEventListener("unhandledrejection", (ev) => fake.errors.push(String(ev.reason?.message || ev.reason)));
window.addEventListener("hass-notification", (ev) => fake.messages.push(ev.detail.message));
navigator.clipboard.writeText = async (text) => fake.copied.push(text);

// the time stands still, so "2 h" stays that
const NOW = Date.parse("2026-12-15T12:00:00Z");
Date.now = () => NOW;
const hoursAgo = (hours) => new Date(NOW - hours * 3600_000).toISOString();

// --- installed apps ---

// a running container, unless `changes` say otherwise
const container = (service, changes = {}) => ({
  key: service,
  name: service,
  service,
  image: `example/${service}`,
  state: "running",
  health: null,
  started: hoursAgo(2),
  finished: null,
  exit_code: null,
  reason: null,
  restarts: 0,
  cpu: 1.5,
  memory: 100 * 1024 ** 2,
  tracked: false,
  latest: null,
  required: false,
  held: null,
  upstream: null,
  is_self: false,
  ...changes,
});

const STOPPED = { state: "exited", started: null, finished: hoursAgo(1), exit_code: 0, cpu: null, memory: null };

// an app the user wrote, unless `changes` say otherwise
const app = (key, name, changes = {}) => ({
  key,
  name,
  icon: null,
  version: "1.0",
  compose: true,
  editable: true,
  configurable: true,
  managed: true,
  described: false,
  store: false,
  source: null,
  source_removed: false,
  launcher: false,
  busy: null,
  progress: null,
  web: null,
  device_id: `device-${key}`,
  entities: 0,
  entity_devices: [],
  containers: [container("web")],
  jobs: [],
  required_by: [],
  dependents: [],
  variants: {}, // {service: { of, name }}: runs in place of another one
  history: [],
  include: "",
  exclude: "",
  upstream: "",
  allow_db_minor: false,
  update: null,
  ...changes,
});

const serviceUpdate = (service, changes = {}) => ({
  service,
  image: `example/${service}`,
  current: "1.0",
  latest: "2.0",
  required: false,
  held: null,
  ...changes,
});

const update = (changes = {}) => ({
  installed: "1.0",
  latest: "2.0",
  available: true,
  error: null,
  blocked: null,
  new_access: [],
  store: true,
  release_notes: "Big news",
  homepage: "https://example.com",
  changes: [serviceUpdate("web")],
  kept: [],
  ...changes,
});

const JOBS = [
  {
    service: "backup",
    schedule: { at: "03:00", days: ["mon", "fri"] },
    running: false,
    automation: "automation.backup",
    automation_id: "backup",
    automation_on: true,
    last: { exit_code: 2, started: hoursAgo(1.1), finished: hoursAgo(1), reason: "disk full" },
  },
  { service: "clean", schedule: null, running: false, automation: null, last: null },
];

const APPS = [
  app("nextcloud", "Nextcloud", {
    store: true,
    source: "CasaOS",
    web: [8080, "/", null],
    launcher: true,
    entities: 5,
    entity_devices: ["one", "two"],
    history: ["0.9", "0.8"],
    variants: { "vision-cuda": { of: "vision", name: "cuda" } },
    dependents: ["paperless"],
    update: update({
      changes: [serviceUpdate("web"), serviceUpdate("db", { current: "15", latest: "16", held: "15.4" })],
      kept: [{ service: "cache", image: "redis:7", latest: "8", held: null }],
    }),
    containers: [
      container("web", { latest: "2.0", required: true }),
      container("db", { held: "15.4", restarts: 3 }),
      container("cache", { upstream: "8.0", health: "unhealthy" }),
    ],
  }),
  app("custom", "My <b>own</b> app", {
    described: true,
    include: "^v",
    update: update({ store: false, release_notes: null }),
    containers: [
      container("web", { tracked: true, latest: "2.0" }),
      container("db", { latest: "17" }),
      container("broken", { ...STOPPED, exit_code: 1, reason: "no <config> found" }),
    ],
  }),
  app("jobs", "Jobs", { store: true, source_removed: true, jobs: JOBS, containers: [container("backup", { ...STOPPED, exit_code: 2 })] }),
  app("homeassistant", "Home Assistant", { containers: [container("homeassistant", { is_self: true })] }),
  app("frigate", "Frigate", { store: true, update: update({ blocked: "It asks for more access", new_access: ["Device /dev/ttyUSB0"] }) }),
  app("offline", "Offline", { update: update({ available: false, error: "404 not found" }) }),
  app("package", "Package", { store: true, update: update({ latest: "1.0 (package 3)", changes: [], release_notes: null }) }),
  app("skipped", "Skipped", { update: update(), required_by: ["nextcloud"] }),
  app("old", "Old", { compose: false, editable: false, configurable: false, containers: [container("old", STOPPED)] }),
  app("looping", "Looping", { containers: [container("web", { state: "restarting" })] }),
  app("slow", "Slow start", { containers: [container("web", { health: "starting" })] }),
];

const BUSY_APPS = [app("new", "New", { busy: "install", progress: 40 }), app("waiting", "Waiting", { busy: "waiting for db" })];

const state = () => ({
  now: new Date(NOW).toISOString(),
  host: { name: "nas", version: "27.5", arch: "amd64", containers: 20, running: 15 },
  disk: {
    images_size: 9e9,
    images_unused: 3,
    images_reclaimable: 2e9,
    volumes_size: 5e8,
    volumes_unused: 1,
    volumes_reclaimable: 1e8,
    build_cache_size: 3e7,
  },
  read_only: Boolean(options.readOnly),
  mounted: ["/srv/apps"],
  apps_root: "/srv/apps",
  data_root: "/srv/data",
  apps: options.empty ? [] : [...APPS, ...(options.busy ? BUSY_APPS : [])],
});

// --- the dialogs of an app ---

const GPU = { key: "GPU", label: "Graphics card", type: "text", default: "0" };
const MODEL = { key: "MODEL", label: "Model", type: "text", required: true, default: "" };

const SERVICES = [
  {
    name: "web",
    image: "example/web",
    description: "The web app",
    optional: false,
    on: true,
    needed_by: [],
    ports: [{ name: "80", description: "Web UI" }],
  },
  { name: "cache", image: "redis", optional: true, on: true, needed_by: ["web"] },
  { name: "ml", image: "example/ml", optional: true, on: false, needed_by: [], variables: [MODEL] },
  {
    name: "vision",
    image: "example/vision:1",
    description: "Finds faces",
    optional: true,
    on: true,
    needed_by: [],
    variant: "default",
    detected: options.noGpu ? "default" : "cuda",
    variants: [
      { name: "default", service: "vision", image: "example/vision:1", description: "Finds faces", when: [], fits: true, access: [] },
      {
        name: "cuda",
        service: "vision-cuda",
        image: "example/vision:1-cuda",
        description: "On the graphics card",
        when: ["gpu:nvidia"],
        fits: !options.noGpu,
        access: options.gpuAccess || [],
        variables: [GPU],
      },
    ],
  },
];

const requirement = (kind, name, changes = {}) => ({ key: `${kind}:${name}`, kind, name, required: true, met: true, ignored: false, ...changes });

// ports and devices are looked at after a dialog opens
const REQUIRES = [
  requirement("app", "mosquitto"),
  requirement("app", "redis", { required: false, met: false }),
  requirement("device", "/dev/ttyUSB0", { met: null }),
  requirement("port", "nas:5432", { met: null }),
];

// `missing`, `stopped` and `ignored` in the options are names of requirements;
// `missingAs`: what is missing for an install with this name
const requirements = ({ name }) => {
  const missing = [...(options.missing || []), ...(options.stopped || []), ...(options.missingAs?.[name] || [])];
  return REQUIRES.map((r) => ({
    ...r,
    met: (r.met ?? true) && !missing.includes(r.name),
    stopped: (options.stopped || []).includes(r.name),
    ignored: (options.ignored || []).includes(r.name),
  }));
};

// what an app needs and adds: the same in About and in the install dialog
const DEFINITION = {
  services: SERVICES,
  requires: REQUIRES,
  mqtt: { available: false },
  entities: [{ platform: "binary_sensor", name: "Door", key: "door" }],
};

const about = () => ({
  ...DEFINITION,
  tagline: "Your files",
  description: "Keeps files",
  listed: true,
  author: "Somebody",
  categories: ["Files"],
  tips: "Change the password",
  repository: "CasaOS",
  repository_removed: false,
  repository_url: "https://example.com/store",
  website: "https://example.com",
  project: null,
  ports: [80, 443],
  access: ["Device /dev/dri"],
});

const environment = () => ({
  services: { web: { TZ: "UTC", DB_PASSWORD: "secret", MINE: "1" }, db: {} },
  labels: { DB_PASSWORD: { label: "Password of the database", secret: true } }, // of the store
  custom: { web: ["MINE"] }, // added by the user
  changed: { web: { TZ: "Europe/Sofia" } }, // changed by the user; this is the app's value
});

const volumes = () => ({
  services: {
    web: [
      { source: "/srv/data/files", target: "/data", read_only: false, yours: false },
      { source: "/srv/ha", target: "/ha", read_only: true, yours: true },
    ],
  },
  workspaces: {},
  suggestions: {
    home_assistant: [{ source: "/srv/ha", target: "/config" }],
    volumes: [{ source: "photos", app: "immich" }],
    apps: { package: [{ source: "/srv/media", target: "/media" }] },
  },
});

// --- the app store ---

const storeApp = (id, name, changes = {}) => ({
  id,
  app_id: id,
  repo_id: "casaos",
  name,
  tagline: `About ${name}`,
  icon: null,
  version: "1.0",
  categories: ["media"],
  background: false,
  supported: true,
  installed: null,
  installing: null,
  ...changes,
});

const STORE = {
  repositories: [
    { id: "casaos", name: "CasaOS", error: null },
    { id: "mine", name: "Mine", error: "git failed" },
  ],
  apps: [
    storeApp("wiki", "Wiki", { repo_id: "mine", categories: ["Tools"] }),
    storeApp("nextcloud", "Nextcloud", { installed: "nextcloud" }),
    storeApp("loading", "Loading app", { installing: "loading" }),
    storeApp("arm", "Arm only", { supported: false }),
    ...Array.from({ length: 66 }, (_, i) => storeApp(`more-${i}`, `More ${i}`)),
  ],
};

// whether Wiki can be installed with this name and web port
function installCheck({ web_port: port = 8080 } = {}) {
  const taken = (options.takenPorts || []).includes(port);
  return {
    requested_web_port: port,
    web_port: taken ? port + 1 : port, // a free one
    web_port_taken: taken,
    ports: [port],
    busy: [], // other ports of the app that are in use
    name_error: null,
    existing_data: null, // a data folder that has files already
    reinstall: false,
    values: {}, // of the earlier install
    access: [], // to the host: the user has to allow it
    variants_access: { vision: { default: [], cuda: options.gpuAccess || [] } },
    ...options.install,
  };
}

const wiki = () => ({
  ...DEFINITION,
  // not installed: no variant runs
  services: SERVICES.map(({ variant, ...service }) => service),
  name: "Wiki",
  tagline: "Write together",
  description: options.description || "Notes for a team",
  version: "1.0",
  author: "Wiki team",
  categories: ["Tools"],
  website: "https://example.com/wiki",
  source: "https://example.com/source",
  repository: "Mine",
  repository_url: "https://example.com/store",
  tips: "Log in as admin",
  web_port: 8080,
  ports: installCheck(),
  variables: options.serviceVariables ? [{ ...MODEL, services: ["ml"] }] : [
    { ...GPU, services: ["vision-cuda"] },
    { key: "TITLE", label: "Title", type: "text", required: true, default: "My wiki" },
    { key: "MAIL", label: "Mail", type: "email", required: true, default: "" },
    { key: "SECRET", label: "Secret", type: "random" },
    { ...MODEL, services: ["ml"] },
  ],
  jobs: [{ service: "backup", schedule: { every: 7200 } }],
});

// --- images & volumes ---

const resources = () => ({
  pruning: false,
  images: [
    { id: "sha256:0123456789abcdef", tags: [], size: 1e6, created: 1.7e9, in_use: false },
    { id: "sha256:fedcba9876543210", tags: ["example/web:1.0"], size: 3e9, created: 1.7e9, in_use: true },
  ],
  volumes: [{ name: "photos", driver: "local", project: "immich" }],
  networks: [{ name: "bridge", driver: "bridge", project: null }],
});

// --- Home Assistant ---

// websocket command -> its answer
const ANSWERS = {
  state,
  store: () => (options.empty ? { repositories: [], apps: [] } : STORE),
  resources,
  "store/app": wiki,
  "store/ports": installCheck,
  requirements,
  "app/about": about,
  "app/environment": environment,
  "app/volumes": volumes,
  "app/services": () => (options.noOptional ? SERVICES.filter((s) => !s.optional) : SERVICES),
  "app/action": () => null,
};

// Home Assistant action -> its answer
const ACTION_ANSWERS = { prune: { removed: 4, space_reclaimed: 5 * 1024 ** 2 }, run_job: { duration: 75 } };

async function act(name, data) {
  fake.calls.push([name, data]);
  await wait(options.slowCalls || 5);
  if (options.callError) throw { message: options.callError };
}

fake.hass = {
  language: options.language || "en",
  entities: Object.fromEntries(
    APPS.map(({ key, device_id }) => [`update.${key}`, { entity_id: `update.${key}`, device_id, translation_key: "update" }]),
  ),
  states: { "update.skipped": { attributes: { skipped_version: "2.0" } } },
  connection: {
    async sendMessagePromise({ type, ...data }) {
      const command = type.replace("docker_apps/", "");
      if (command === "app/action") await act(command, data);
      await wait(5);
      if (options.loadError) throw { code: "failed", message: options.loadError };
      return structuredClone(ANSWERS[command](data));
    },
    async subscribeMessage(show, { container: name }) {
      fake.logs.push(name);
      fake.showLog = show;
      show({ lines: [`\x1b[31mRed\x1b[0m line of ${name}`] });
      return () => fake.logs.splice(fake.logs.indexOf(name), 1);
    },
  },
  async callService(domain, service, data) {
    await act(`${domain}.${service}`, data);
    return { response: ACTION_ANSWERS[service] };
  },
};

// the elements of Home Assistant that the panel uses
customElements.define("ha-menu-button", class extends HTMLElement {});
customElements.define(
  "ha-markdown",
  class extends HTMLElement {
    set content(text) {
      this.textContent = text;
    }
  },
);
customElements.define("ha-icon", class extends HTMLElement {});

const style = document.createElement("style");
style.textContent = `
  :root { --primary-color: #03a9f4; --primary-text-color: #212121; --secondary-text-color: #727272; --divider-color: #e0e0e0;
    --card-background-color: #fff; --primary-background-color: #fafafa; --secondary-background-color: #e5e5e5; }
  body { margin: 0; font: 14px/1.4 sans-serif; }`;
document.head.append(style);

await import("/www/docker-apps-panel.js");
const panel = Object.assign(document.createElement("docker-apps-panel"), { hass: fake.hass, narrow: false });
document.body.append(panel);
fake.panel = panel;
