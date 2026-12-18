// Docker Apps panel: apps, store, resources and live logs, in small Lit components.
// Lit is a file next to this one, so it works offline and without a build step.
// cspell:words autorenew unsub
import { LitElement, html, nothing, unsafeCSS } from "./lit-core.min.js";

// --- component helper ---

// A property worked out from others: computed(({ app }) => app.name). It notes what
// the function reads from the element, and runs it again only when one of those is
// another value. Like properties, objects are compared as a whole: replace, don't change.
const computed = (compute) => {
  const results = new WeakMap(); // element -> { reads, value }
  return {
    get() {
      const last = results.get(this);
      if (last?.reads.every(([name, value]) => Object.is(this[name], value))) return last.value;
      const reads = [];
      const note = (element, name) => {
        reads.push([name, element[name]]);
        return reads.at(-1)[1];
      };
      const value = compute(new Proxy(this, { get: note }));
      results.set(this, { reads, value });
      return value;
    },
  };
};

// A component from its parts. A property is its initial value, or a function that makes
// it (for objects); or Lit's options in {}, plus `value`; or computed() from the others.
// `template` gets the element.
// `methods` go on the prototype, getters and Lit's own hooks (updated, ...) too.
const component = ({ id, template, properties = {}, methods = {}, style = "", connected, disconnected }) => {
  // the page can load the module again after Home Assistant restarts
  if (customElements.get(id)) return customElements.get(id);

  const all = Object.entries(properties).map(([name, options]) => [name, options?.constructor === Object ? options : { value: options }]);
  const isComputed = ([, options]) => Boolean(options.get);
  const own = all.filter((property) => !isComputed(property));

  class Component extends LitElement {
    // set from templates and scripts, never as HTML attributes
    static properties = Object.fromEntries(own.map(([name, options]) => [name, { attribute: false, ...options }]));
    static styles = unsafeCSS(style);

    constructor() {
      super();
      for (const [name, { value }] of own) {
        if (value !== undefined) this[name] = typeof value === "function" ? value() : value;
      }
    }

    connectedCallback() {
      super.connectedCallback();
      connected?.call(this);
    }

    disconnectedCallback() {
      super.disconnectedCallback();
      disconnected?.call(this);
    }

    render() {
      return template.call(this, this);
    }
  }

  Object.defineProperties(Component.prototype, {
    ...Object.getOwnPropertyDescriptors(methods),
    ...Object.fromEntries(all.filter(isComputed)),
  });
  customElements.define(id, Component);
  return Component;
};

const emit = (element, type, detail) => element.dispatchEvent(new CustomEvent(type, { detail, bubbles: true, composed: true }));

// --- texts ---

// Translations: the English text is the key and {name} fills in a value. The panel
// speaks Home Assistant's language where it has a translation, else English. The
// file is loaded with this file's version, so a new version isn't cached. Without
// it (not found, or blocked) the panel still works, in English.
const { TRANSLATIONS } = await import(new URL(`docker-apps-i18n.js${new URL(import.meta.url).search}`, import.meta.url)).catch((err) => {
  console.warn("Docker Apps: no translations", err);
  return { TRANSLATIONS: {} };
});
let LANG = "en";
// "Installed|app" is "Installed" in English: the part after | tells apart two
// uses of one English word that other languages say differently
const t = (text, vars = {}) =>
  ((TRANSLATIONS[LANG] || {})[text] ?? text.split("|")[0]).replace(/\{(\w+)\}/g, (match, key) => (Object.hasOwn(vars, key) ? vars[key] : match));

const decode = (text) => text.replace(/&#(\d+);/g, (_, n) => String.fromCharCode(n)).replaceAll("&amp;", "&");

// a translated text with <code> or <b> in it; a value can be a template
const rich = (text, vars = {}) =>
  t(text)
    .split(/(<code>.*?<\/code>|<b>.*?<\/b>|\{\w+\})/)
    .map((part) => {
      if (part.startsWith("<code>")) return html`<code class="tag">${decode(part.slice(6, -7))}</code>`;
      if (part.startsWith("<b>")) return html`<b>${decode(part.slice(3, -4))}</b>`;
      const key = part.match(/^\{(\w+)\}$/)?.[1];
      return key && Object.hasOwn(vars, key) ? vars[key] : decode(part);
    });

// --- plain helpers ---

const DOMAIN = "docker_apps";
const REFRESH_MS = 5000;
const RETRY_MS = 1000;
const PRUNE_POLL_MS = 3000;
// websocket commands that answer in the user's language
const LOCALIZED = new Set(["state", "store", "store/app", "app/about", "app/services"]);
const STORE_PAGE = 60;
const PORT_CHECK_MS = 400; // typing pause before the web port is checked again
const LOG_LINES_MAX = 5000; // above this the log view keeps only the newest lines
const LOG_LINES_KEEP = 4000;
// terminal color codes in logs; the log view shows plain text
const ANSI_CODES = /\x1b\[[0-9;?]*[A-Za-z]/g;
// tab -> URL hash, so a refresh opens the same tab
const TABS = { apps: ["installed", "Installed"], store: ["app-store", "App store"], resources: ["images-volumes", "Images & volumes"] };
const tabFromHash = () => Object.keys(TABS).find((t) => `#${TABS[t][0]}` === location.hash) || "apps";

const bytes = (value) => {
  if (value === null || value === undefined) return "–";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let v = value;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v.toFixed(i > 1 ? 1 : 0)} ${units[i]}`;
};

// a new set, with the key if it was not there, else without it
const toggled = (set, key) => new Set(set.has(key) ? [...set].filter((k) => k !== key) : [...set, key]);

// server time minus browser time, set on every state load
let clockOffset = 0;

const since = (iso) => {
  if (!iso) return "–";
  const seconds = Math.max(0, (Date.now() + clockOffset - new Date(iso).getTime()) / 1000);
  if (seconds < 3600) return t("{n} min", { n: Math.floor(seconds / 60) });
  if (seconds < 86400) return t("{n} h", { n: Math.floor(seconds / 3600) });
  return t("{n} d", { n: Math.floor(seconds / 86400) });
};

// a stop by the user or Docker ends with 0, 130 (interrupt), 137 (kill) or 143
// (terminate); other codes mean the container failed
const failed = (c) => c.state !== "running" && c.exit_code != null && ![0, 130, 137, 143].includes(c.exit_code);

const STATUS_ICONS = { ok: "check-circle", warn: "alert", bad: "alert-circle", off: "stop-circle-outline", busy: "progress-clock", info: "information" };

// what the server says an app is doing, in words
const BUSY_LABELS = {
  install: "Installing…",
  update: "Updating…",
  recreate: "Recreating…",
  rollback: "Rolling back…",
  uninstall: "Removing…",
};
const busyLabel = (busy) =>
  busy.startsWith("waiting for ")
    ? t("Waiting for {what}", { what: busy.slice("waiting for ".length) })
    : t(BUSY_LABELS[busy] || busy);

// the containers that run all the time: not the jobs, which run now and then
// the name of a service of an app: a variant has the one of the service it is for
const serviceName = (app, service) => app.variants?.[service]?.of || service;
const serviceText = (app, service) => [serviceName(app, service), app.variants?.[service]?.name].filter(Boolean).join(" · ");

const steadyContainers = (app) => app.containers.filter((c) => !(app.jobs || []).some((j) => j.service === c.service));

const appStatus = (app) => {
  if (app.busy) return ["busy", busyLabel(app.busy)];
  const containers = steadyContainers(app);
  // an app of jobs only: scheduled while none runs
  if (!containers.length && app.jobs?.length) return app.jobs.some((j) => j.running) ? ["busy", "Job running"] : ["info", "Scheduled"];
  const running = containers.filter((c) => c.state === "running");
  // a container that keeps failing is mostly between two starts
  if (containers.some((c) => c.state === "restarting")) return ["bad", "Restarting"];
  if (containers.some(failed)) return ["bad", running.length ? "Partly failed" : "Failed"];
  if (!running.length) return ["off", "Stopped"];
  if (running.some((c) => c.health === "unhealthy")) return ["bad", "Unhealthy"];
  if (running.some((c) => c.health === "starting")) return ["warn", "Starting"];
  if (running.length < containers.length) return ["warn", "Partly running"];
  return ["ok", "Running"];
};

const DAY_NAMES = { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" };

// when a job runs, as the app sets it (the user can change it in its automation)
const scheduleText = (schedule) => {
  if (!schedule) return t("On demand");
  if (schedule.every) {
    const minutes = schedule.every / 60;
    return minutes < 60 ? t("Every {n} min", { n: minutes }) : t("Every {n} h", { n: minutes / 60 });
  }
  if (schedule.days?.length && schedule.days.length < 7) {
    return t("{days} at {time}", { days: schedule.days.map((d) => t(DAY_NAMES[d] || d)).join(", "), time: schedule.at });
  }
  return t("Daily at {time}", { time: schedule.at });
};

const seconds = (value) => {
  if (value == null) return "–";
  if (value < 60) return t("{n} s", { n: Math.round(value) });
  if (value < 3600) return t("{n} min", { n: Math.round(value / 60) });
  return t("{n} h", { n: Math.round(value / 360) / 10 });
};

const containerStatus = (c) => {
  if (failed(c)) return ["bad", `${t(c.state)} (${c.exit_code})`];
  if (c.state !== "running") return ["off", c.state];
  if (c.health === "unhealthy") return ["bad", "unhealthy"];
  if (c.health === "starting") return ["warn", "starting"];
  return ["ok", c.health || "running"];
};

// The app runs on the Docker host, reached at the same address as Home Assistant.
const webUrl = ([port, path, scheme]) => `${scheme || "http"}://${location.hostname}:${port}${path}`;

// copies a text; navigator.clipboard is only there on https (and localhost), a
// Home Assistant on http copies through a hidden field in the open dialog
const copyText = async (text, root) => {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const field = document.createElement("textarea");
    field.value = text;
    field.setAttribute("readonly", "");
    field.style.cssText = "position: fixed; opacity: 0; pointer-events: none";
    root.append(field);
    field.select();
    const copied = document.execCommand("copy");
    field.remove();
    return copied;
  }
};

const reclaimable = (disk) => (disk?.images_reclaimable || 0) + (disk?.volumes_reclaimable || 0);

// an error's text: an Error, Home Assistant's { code, message }, or a
// connection's { error: { code, message } }
const errorText = (err) => err?.message || err?.error?.message || (typeof err === "object" ? JSON.stringify(err) : String(err));

// --- styles ---
// every component has its own shadow root, so each takes the parts it uses

// The design agreement, docs/DESIGN.md: the text styles and spaces of the dialogs and
// the app cards. A new one is added there first.
const TEXT = {
  app: "font-size: 20px; line-height: 26px; font-weight: 500;",
  title: "font-size: 16px; line-height: 22px; font-weight: 500;",
  heading: "font-size: 14px; line-height: 20px; font-weight: 500;",
  body: "font-size: 14px; line-height: 20px; font-weight: 400;",
  small: "font-size: 13px; line-height: 18px; font-weight: 400;",
  label: "font-size: 12px; line-height: 16px; font-weight: 400;",
};
const SPACE = { xs: "4px", s: "8px", m: "12px", l: "16px" };

// what a user could type: a path, a port, an image, a variable
const CODE = `code.tag { ${TEXT.label} padding: 0 ${SPACE.xs}; border-radius: 4px; background: rgba(127,127,127,.18); overflow-wrap: anywhere; }`;

const BASE = `
  :host { display: block; min-width: 0; }
  :host([hidden]), [hidden] { display: none !important; }
  .row { display: flex; align-items: center; gap: 12px; min-width: 0; }
  .grow { flex: 1; min-width: 0; }
  .name { ${TEXT.title} overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .name app-chip { margin-left: 8px; vertical-align: middle; font-weight: 400; }
  .muted { color: var(--secondary-text-color); ${TEXT.small} }
  .ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .text { ${TEXT.body} }
  .hint { margin-top: 12px; }
  code, .mono { font-family: var(--ha-font-family-code, monospace); ${TEXT.small} }
  ${CODE}
  a { color: var(--primary-color); }
  .empty { padding: 48px 16px; text-align: center; color: var(--secondary-text-color); }
  ul.list { margin: 0; padding-left: 20px; line-height: 1.8; font-size: 14px; }

  .card { background: var(--card-background-color); border-radius: var(--ha-card-border-radius, 12px);
    box-shadow: var(--ha-card-box-shadow, none); border: 1px solid var(--divider-color); box-sizing: border-box; min-width: 0; }
  .card > .section { padding: 12px 16px; }
  .card > .section + .section { border-top: 1px solid var(--divider-color); }
  .app-icon { width: 44px; height: 44px; border-radius: 10px; object-fit: contain; flex: none;
    background: var(--secondary-background-color); display: grid; place-items: center; color: var(--secondary-text-color); }

  /* a button or link around a chip */
  .chip-action { display: inline-flex; padding: 0; border: none; border-radius: 12px; background: none; font: inherit;
    cursor: pointer; text-decoration: none; }
  app-banner .title { font-weight: 500; font-size: 14px; }
  .notice { display: flex; gap: 10px; align-items: flex-start; padding: 12px 14px; border-radius: 10px; margin-bottom: 12px; font-size: 14px;
    background: rgba(var(--rgb-warning-color, 255,152,0), .12); }

  button.btn { font: inherit; font-size: 14px; padding: 8px 16px; border-radius: 8px; cursor: pointer; white-space: nowrap;
    border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); }
  button.btn.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: var(--primary-color); }
  button.btn.danger { color: var(--error-color, #db4437); }
  button.btn.primary.danger { background: var(--error-color, #db4437); border-color: var(--error-color, #db4437); color: #fff; }
  button:disabled { opacity: .45; cursor: default; }
  .icon-btn { width: 36px; height: 36px; border-radius: 50%; border: none; background: transparent; cursor: pointer;
    color: var(--secondary-text-color); display: inline-grid; place-items: center; flex: none; }
  .icon-btn:hover:not(:disabled) { background: var(--secondary-background-color); color: var(--primary-text-color); }
  .icon-btn.small { width: 32px; height: 32px; }
  .icon-btn.small ha-icon { --mdc-icon-size: 18px; }

  input, select { padding: 8px 10px; border-radius: 8px; font: inherit; box-sizing: border-box;
    border: 1px solid var(--divider-color); background: var(--card-background-color); color: inherit; }
  .toggle { display: inline-flex; align-items: center; gap: 8px; font-size: 14px; cursor: pointer; user-select: none; }
  /* one switch size everywhere; the label makes the target larger */
  .toggle input { width: 30px; height: 18px; flex: none; appearance: none; border-radius: 9px; background: var(--disabled-color, #bdbdbd);
    position: relative; cursor: pointer; transition: background .15s; margin: 0; padding: 0; border: none; }
  .toggle input::after { content: ""; position: absolute; top: 2px; left: 2px; width: 14px; height: 14px; border-radius: 50%;
    background: #fff; transition: left .15s; }
  .toggle input:checked { background: var(--primary-color); }
  .toggle input:checked::after { left: 14px; }
  .toggle input:disabled { opacity: .4; }
  /* a visible focus ring for keyboard users, in every control */
  button:focus-visible, a:focus-visible, input:focus-visible, select:focus-visible, summary:focus-visible {
    outline: 2px solid var(--primary-color); outline-offset: 2px; }
  @media (max-width: 600px) {
    /* touch targets of 44 px (40 px for row tools) */
    .icon-btn { width: 44px; height: 44px; } .icon-btn.small { width: 40px; height: 40px; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; }
  }
`;

// the buttons and fields above a list
const TOOLBAR = `.toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 16px; }`;

// why a container or a job failed
const REASON = `.reason { margin-top: 4px; font-size: 13px; overflow-wrap: anywhere;
    color: color-mix(in srgb, var(--error-color, #db4437) 70%, var(--primary-text-color)); }`;

const VIEW = `
  ${BASE}
  .tiles { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); margin-bottom: 16px; }
  .tile { background: var(--card-background-color); border: 1px solid var(--divider-color);
    border-radius: var(--ha-card-border-radius, 12px); padding: 12px 14px; }
  .tile .value { font-size: 22px; font-weight: 500; }
  .tile .label { font-size: 12px; color: var(--secondary-text-color); text-transform: uppercase; letter-spacing: .04em; }
  .tile.accent .value { color: var(--primary-color); }
  ${TOOLBAR}
  .toolbar input:not([type="checkbox"]) { flex: 1; min-width: 160px; }
  .grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); align-items: start; }
  .grid > .empty { grid-column: 1 / -1; }
  @media (max-width: 600px) {
    .grid { grid-template-columns: 1fr; }
    /* one compact row of numbers, then the apps */
    .tiles { grid-template-columns: repeat(auto-fit, minmax(70px, 1fr)); gap: 6px; margin-bottom: 12px; }
    .tile { padding: 6px 8px; } .tile .value { font-size: 17px; } .tile .label { font-size: 10px; }
  }
`;

// a row of a container or a job
const ROW = `
  ${BASE}
  .container { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 4px 10px; align-items: center;
    padding: 10px 0; border-top: 1px solid var(--divider-color); }
  .info { min-width: 0; }
  .line { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 12px; color: var(--secondary-text-color); }
  .tools { display: flex; align-items: center; gap: 2px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; flex: none; background: var(--secondary-text-color); }
  .dot.ok { background: var(--success-color, #43a047); }
  .dot.warn { background: var(--warning-color, #ef8a00); }
  .dot.bad { background: var(--error-color, #db4437); }
  ${REASON}
  @media (max-width: 600px) {
    .line { font-size: 13px; }
  }
`;

// between the blocks of a dialog: notes and sections
const BLOCK_GAP = SPACE.s;

// what is in a dialog
const DIALOG = `
  ${BASE}
  label { display: block; margin: ${SPACE.m} 0 ${SPACE.xs}; ${TEXT.small} color: var(--secondary-text-color); }
  label.toggle { display: flex; color: inherit; ${TEXT.body} margin: ${SPACE.l} 0 0; }
  input, select { width: 100%; padding: ${SPACE.s} ${SPACE.m}; ${TEXT.body} }
  input.mono { ${TEXT.body} }
  button.btn { ${TEXT.body} }
  input:disabled, select:disabled { opacity: .6; }
  input.invalid { border-color: var(--error-color, #db4437); }
  li { overflow-wrap: anywhere; }
  /* blocks: notes and sections */
  app-banner { margin-top: ${BLOCK_GAP}; }
  .notes { display: grid; gap: ${BLOCK_GAP}; margin-top: ${BLOCK_GAP}; }
  .notes:not(:has(> :not([hidden]))) { display: none; }
  .notes > * { margin: 0; }
  .consent { border-top: 1px solid var(--divider-color); margin-top: ${SPACE.s}; padding-top: ${SPACE.s}; }
  .consent label.toggle { margin: 0; }
  .groups { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: ${SPACE.xs} ${SPACE.m}; margin: 0; }
  .groups dt { color: var(--secondary-text-color); }
  .groups dd { margin: 0; }
  app-banner > .text + .text, .groups + .text { margin-top: ${SPACE.xs}; }
  h3 { ${TEXT.heading} color: var(--secondary-text-color); margin: ${SPACE.l} 0 ${SPACE.xs}; }
  /* rows (<item-row>) of a list; a switch row is a label around its row */
  label.option { display: block; margin: 0; cursor: pointer; }
  :is(item-row, label.option) { padding: ${SPACE.s} 0; }
  :is(item-row, label.option):first-child { padding-top: 0; }
  :is(item-row, label.option):last-child { padding-bottom: 0; }
  label.option > item-row { padding: 0; }
  :is(item-row, label.option) + .hint { margin-top: 0; }
  :is(item-row, label.option) + :is(item-row, label.option) { border-top: 1px solid var(--divider-color); }
  input[type="radio"] { flex: none; width: 20px; height: 20px; margin: 0; accent-color: var(--primary-color); }
  * + labeled-field, labeled-field + *, form-fields + form-fields { margin-top: ${SPACE.m}; }
  .link { border: none; background: none; padding: 8px; border-radius: 8px; font-family: inherit; ${TEXT.small} color: var(--primary-color); cursor: pointer; }
  item-row > .link { margin-right: -${SPACE.s}; }
  .count { margin-right: auto; align-self: center; ${TEXT.small} color: var(--secondary-text-color); }
  .md { font-size: 14px; line-height: 1.5; white-space: pre-wrap; max-height: 240px; overflow: auto;
    padding: ${SPACE.m}; border-radius: 10px; background: var(--secondary-background-color); }
  .md ha-markdown { white-space: normal; }
  .versions { display: flex; align-items: center; gap: ${SPACE.s}; font-size: 18px; margin: ${SPACE.xs} 0 ${SPACE.s}; flex-wrap: wrap; }
  .versions .mono { font-size: 18px; }
  .versions .from { color: var(--secondary-text-color); }
  .versions .to { color: var(--primary-color); font-weight: 500; }
`;

const TABLE = `
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  th, td { text-align: left; padding: 8px; border-bottom: 1px solid var(--divider-color); vertical-align: middle; }
  th { color: var(--secondary-text-color); font-weight: 500; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
  .scroll { overflow-x: auto; }
`;

// --- template parts ---

const icon = (name) => html`<ha-icon icon=${`mdi:${name}`}></ha-icon>`;

// `title` is translated here (an already translated one stays as it is)
const iconButton = (name, title, onClick, { disabled = false, small = false } = {}) =>
  html`<button class="icon-btn ${small ? "small" : ""}" title=${t(title)} aria-label=${t(title)} ?disabled=${disabled} @click=${onClick}>${icon(name)}</button>`;

const tile = (value, label, accent = false) => html`<div class="tile ${accent ? "accent" : ""}"><div class="value">${value}</div><div class="label">${t(label)}</div></div>`;

// A short state with a color: `kind` is ok, warn, busy, bad, off or info.
component({
  id: "app-chip",
  properties: { kind: "off", icon: {} },
  template: ({ kind, icon: name }) => html`<span class="chip ${kind}">${name ? icon(name) : nothing}<slot></slot></span>`,
  style: `
    :host { display: inline-flex; }
    :host([hidden]) { display: none; }
    .chip { ${TEXT.label} padding: 0 ${SPACE.s}; min-height: 20px; border-radius: 10px; white-space: nowrap; display: inline-flex; align-items: center; gap: ${SPACE.xs}; }
    /* the text mixed toward the theme's text color: readable (4.5:1) on the light tint in
       light and dark themes; an icon tells the state without color too */
    .chip.ok { background: rgba(var(--rgb-success-color, 67,160,71), .14);
      color: color-mix(in srgb, var(--success-color, #43a047) 55%, var(--primary-text-color)); }
    .chip.warn, .chip.busy { background: rgba(var(--rgb-warning-color, 255,152,0), .16);
      color: color-mix(in srgb, var(--warning-color, #ef8a00) 50%, var(--primary-text-color)); }
    .chip.bad { background: rgba(var(--rgb-error-color, 219,68,55), .14);
      color: color-mix(in srgb, var(--error-color, #db4437) 70%, var(--primary-text-color)); }
    .chip.off { background: var(--secondary-background-color); color: var(--secondary-text-color); }
    .chip.info { background: rgba(var(--rgb-primary-color, 3,169,244), .12);
      color: color-mix(in srgb, var(--primary-color) 60%, var(--primary-text-color)); }
    .chip ha-icon { --mdc-icon-size: 14px; }
  `,
});

// A block of a dialog: an icon with its title, and what belongs to it below. Notes
// (<app-banner> with a heading) and sections (<dialog-section>) share it, so titles,
// left edges and gaps are the same; blocks are BLOCK_GAP apart.
const BLOCK = `
  .block { display: grid; grid-template-columns: 20px minmax(0, 1fr); gap: ${SPACE.xs} ${SPACE.m}; align-items: start; padding: ${SPACE.m}; border-radius: 10px; }
  .block > ha-icon { --mdc-icon-size: 20px; height: 20px; }
  .block > .heading { ${TEXT.heading} overflow-wrap: anywhere; }
  .block > .content { ${TEXT.body} grid-column: 2; }
`;
const block = (iconName, heading, style = "") =>
  html`<div class="block ${style}">${icon(iconName)}<div class="heading">${heading}</div><div class="content"><slot></slot></div></div>`;

// A message in a colored box: `kind` is empty, hold or error. With a `heading` it is
// a note: the icon and the heading on top, what it lists below. Its buttons go in
// the slot "actions".
component({
  id: "app-banner",
  properties: { kind: "", icon: {}, heading: "" },
  template: ({ kind, icon: name, heading }) =>
    heading
      ? block(name, heading, `banner ${kind}`)
      : html`<div class="banner ${kind}">${icon(name)}<div class="grow"><slot></slot></div><slot name="actions"></slot></div>`,
  style: `
    :host { display: block; min-width: 0; margin-top: ${SPACE.m}; }
    :host([hidden]) { display: none; }
    .grow { flex: 1; min-width: 0; }
    .banner { display: flex; align-items: center; gap: ${SPACE.m}; padding: ${SPACE.m}; border-radius: 10px;
      background: rgba(var(--rgb-primary-color, 3,169,244), .10); }
    .banner ha-icon { color: var(--primary-color); }
    ${BLOCK}
    .heading { color: color-mix(in srgb, var(--primary-color) 70%, var(--primary-text-color)); }
    .error .heading { color: color-mix(in srgb, var(--error-color, #db4437) 70%, var(--primary-text-color)); }
    .hold .heading { color: color-mix(in srgb, var(--warning-color, #ef8a00) 50%, var(--primary-text-color)); }
    .banner.hold { background: rgba(var(--rgb-warning-color, 255,152,0), .12); }
    .banner.hold ha-icon { color: var(--warning-color, #ef8a00); }
    .banner.error { background: rgba(var(--rgb-error-color, 219,68,55), .10); }
  `,
});

const banner = (name, body, kind = "") => html`<app-banner .kind=${kind} .icon=${name}>${body}</app-banner>`;

const notice = (name, body) => html`<div class="notice">${icon(name)}<div>${body}</div></div>`;

const list = (items) => html`<ul class="list">${items.map((i) => html`<li>${i}</li>`)}</ul>`;


// Store descriptions and release notes are markdown; HA's own element renders them.
const markdown = (text) => (text && customElements.get("ha-markdown") ? html`<ha-markdown .breaks=${true} .content=${text}></ha-markdown>` : text || nothing);

// an app without a web UI runs in the background: a service (a broker, a database)
// (known only for store apps: another app may serve its UI on the host network)
const backgroundChip = () => html` <app-chip .icon=${"cog-outline"} title=${t("No web UI: it runs in the background")}>${t("Background")}</app-chip>`;

const heldChip = (version, iconName) =>
  html`<app-chip .kind=${"warn"} .icon=${iconName} title=${t("Your compose.override.yaml sets this image. The store's version is {version}.", { version })}>${t("Your version · store has {version}", { version })}</app-chip>`;

// a warning for apps other apps require
const requiredBy = (app) =>
  app.required_by?.length ? banner("alert-outline", t("Required by {apps}: they may stop working.", { apps: app.required_by.join(", ") }), "error") : nothing;

const tag = (text) => html`<code class="tag">${text}</code>`;

// label and values, one group a line
const groups = (rows) => html`<dl class="groups">${rows.map(([label, values]) => html`<dt>${label}</dt><dd>${values.map((value) => html`${value} `)}</dd>`)}</dl>`;

const portsNote = (ports, web) =>
  ports.length ? html`<app-banner .icon=${"lan"} .heading=${t("Exposed ports")}><div>${ports.map((p) => html`${tag(p)} ${p === web ? html`<span class="muted">${t("Web UI")}</span> ` : nothing}`)}</div></app-banner>` : nothing;

// the access texts of the server, by kind; the others stay as they are
const ACCESS_KINDS = [
  ["Capabilities", /^Capability (.+)$/],
  ["Host folders", /^Host folder (.+)$/],
  ["Devices", /^Device (\/.+)$/],
  ["Volumes", /^Existing volume (.+)$/],
];

// what an app may reach on the host; `consent` is the switch of the install dialog
const accessNote = (access, heading, consent = nothing) => {
  if (!access.length) return nothing;
  const rows = ACCESS_KINDS.map(([label, pattern]) => [t(label), access.map((text) => text.match(pattern)?.[1]).filter(Boolean).map(tag)]).filter(([, values]) => values.length);
  const others = access.filter((text) => !ACCESS_KINDS.some(([, pattern]) => pattern.test(text)));
  if (others.length) rows.push([t("Other"), others.map((text) => html`<div>${text}</div>`)]);
  return html`<app-banner .icon=${"shield-alert-outline"} .heading=${heading}>${groups(rows)}${consent}</app-banner>`;
};

const ENTITY_ICONS = {
  sensor: "eye-outline",
  binary_sensor: "checkbox-marked-circle-outline",
  button: "gesture-tap-button",
  number: "ray-vertex",
  switch: "toggle-switch-outline",
};

// A part of a dialog: a block without a color.
component({
  id: "dialog-section",
  properties: { heading: "", icon: "" },
  template: ({ heading, icon: name }) => block(name, heading),
  style: `
    :host { display: block; margin-top: ${BLOCK_GAP}; }
    ${BLOCK}
    .block { color: var(--primary-text-color); }
    .block > ha-icon, .heading { color: var(--secondary-text-color); }
  `,
});

const section = (iconName, heading, body) => html`<dialog-section .icon=${iconName} .heading=${heading}>${body}</dialog-section>`;

// A row of a list in a dialog: services, entities, folders, variants and switches all
// look like this. `heading`, below it `detail` and `lines`; in the slot what is on the
// right: a chip, a switch or a button.
component({
  id: "item-row",
  properties: { heading: {}, icon: "", detail: {}, lines: () => [] },
  template: ({ heading, icon: name, detail, lines }) => html`
    <div class="grow"><div class="heading">${name ? html`${icon(name)} ` : nothing}${heading}</div>
      ${[detail, ...lines].filter(Boolean).map((line) => html`<div class="muted">${line}</div>`)}</div>
    <slot></slot>`,
  style: `
    ${BASE}
    :host { display: flex; align-items: center; gap: ${SPACE.m}; }
    .heading { ${TEXT.body} overflow-wrap: anywhere; }
    .heading ha-icon { --mdc-icon-size: 18px; color: var(--secondary-text-color); }
    .muted { overflow-wrap: anywhere; }
  `,
});

// a row with a switch: a click anywhere on it turns it on or off
const switchRow = ({ name, label = name, detail, lines = [], on, code = false }, onChange) => html`<label class="toggle option">
  <item-row .heading=${label} .detail=${detail} .lines=${lines}>${code ? tag(name) : nothing}<input type="checkbox" name=${name} aria-label=${label}
    .checked=${on} @change=${(ev) => onChange(ev.target.checked)}></item-row></label>`;

// A field with its label. `code`: the variable of the app it sets, on the right; `chip`
// marks it. In the slot the input, and buttons after it.
component({
  id: "labeled-field",
  properties: { label: "", code: "", chip: "", required: false, hint: {} },
  template: ({ label, code, chip, required, hint }) => {
    const named = label && label !== code; // else its name is all there is to say
    return html`<div class="title">${named ? html`<span>${label}${required ? " *" : ""}</span>` : html`${tag(code)}${required ? " *" : ""}`}
        ${chip ? html`<app-chip .kind=${"info"}>${chip}</app-chip>` : nothing}${named && code ? html`<span class="code">${tag(code)}</span>` : nothing}</div>
      <div class="line"><slot></slot></div>${hint ? html`<div class="muted hint">${hint}</div>` : nothing}`;
  },
  style: `
    ${BASE}
    :host { display: block; }
    .title { display: flex; flex-wrap: wrap; align-items: center; gap: ${SPACE.xs} ${SPACE.s}; margin-bottom: ${SPACE.xs}; min-height: 20px; ${TEXT.body} }
    .code { margin-left: auto; }
    .line { display: flex; align-items: center; gap: ${SPACE.xs}; }
    ::slotted(input), ::slotted(select), ::slotted(div) { flex: 1; min-width: 0; }
    .hint { margin-top: ${SPACE.xs}; }
    code.tag { color: var(--secondary-text-color); }
  `,
});

// shows or hides the password in the field before it
const showButton = (shown, onClick) => html`<button type="button" class="link" @click=${onClick}>${t(shown ? "Hide" : "Show")}</button>`;

const REQUIREMENT_KINDS = { app: "App", port: "Port", device: "Device" };
// what `met` says about each kind
const REQUIREMENT_STATES = { app: ["installed", "not installed"], port: ["answers", "doesn't answer"], device: ["found", "not found"] };

// the requirements that stop an install
const unmet = (requires) => (requires || []).filter((r) => r.required && r.met === false);

// What an app requires and the MQTT integration it uses, with their state: a panel
// of the install and the about dialog. What is in its slot goes below the list. Ports
// and devices are looked at after the dialog opens.
component({
  id: "requirement-list",
  properties: {
    panel: {},
    // { app }, or { app_id, name } for a store app to install with this name: an
    // earlier install in its folder can have changed the list
    which: {},
    requires: () => [], // as the dialog got them
    looked: null, // the newest list, after everything was looked at
    mqtt: null,
    checking: false,
  },
  template: ({ looked, requires: given, mqtt, checking }) => {
    const requires = looked || given;
    const item = (name, detail, style, state, note) => ({ name, detail, style, state: t(state), note });
    const named = (r) => (r.kind === "app" ? r.name : tag(r.name));
    const items = requires.map((r) => {
      const [met, missing] = REQUIREMENT_STATES[r.kind];
      const kind = `${t(REQUIREMENT_KINDS[r.kind])}${r.required ? "" : ` · ${t("optional")}`}`;
      if (r.met === true) return item(named(r), kind, "ok", met);
      if (r.met === null) return item(named(r), kind, checking ? "busy" : "off", checking ? "checking…" : "checked at the start");
      if (r.stopped && !r.ignored) return item(named(r), kind, r.required ? "bad" : "off", "stopped");
      if (r.ignored) return item(named(r), kind, "off", r.stopped ? "stopped" : missing, t("Ignored on install: the app starts without it."));
      return item(named(r), kind, r.required ? "bad" : "off", missing);
    });
    if (mqtt) {
      items.push(
        mqtt.available
          ? item("MQTT", t("Integration"), "ok", "set up")
          : item("MQTT", t("Integration"), "warn", "not set up", t("Set up the MQTT integration first, or set the broker in the app later.")),
      );
    }
    if (!items.length) return nothing;
    const missing = unmet(requires).some((r) => !r.ignored);
    return html`<app-banner .icon=${"link-variant"} .heading=${t("Requirements")} .kind=${missing ? "error" : mqtt?.available === false ? "hold" : ""}>
      ${items.map(
        (i) => html`<div class="item"><div class="grow"><span class="what">${i.name}</span> <span class="muted">${i.detail}</span>
          ${i.note ? html`<div class="muted">${i.note}</div>` : nothing}</div>
          <app-chip .kind=${i.style}>${i.state}</app-chip></div>`,
      )}
      <slot></slot></app-banner>`;
  },
  methods: {
    // looks again for another app or name; an empty list takes no place in the dialog
    updated() {
      this.hidden = !(this.looked || this.requires).length && !this.mqtt;
      const asked = JSON.stringify(this.which);
      if (asked === this.asked) return;
      this.asked = asked;
      if (this.which.app_id || this.requires.some((r) => r.met === null)) this.look(asked);
    },

    async look(asked) {
      this.tell(true);
      let looked = null;
      try {
        looked = await this.panel.ws("requirements", this.which);
      } catch (err) {
        this.panel.showError(err);
      }
      if (asked !== this.asked) return; // the answer for an earlier name
      this.looked = looked || this.looked;
      this.tell(false);
    },

    tell(checking) {
      this.checking = checking;
      emit(this, "requirements-changed", { requires: this.looked || this.requires, checking });
    },
  },
  style: `
    ${DIALOG}
    :host { display: block; }
    app-banner { margin: 0; }
    .item { display: flex; align-items: center; gap: ${SPACE.m}; min-height: 20px; }
    .item + .item { margin-top: ${SPACE.xs}; }
    .what { overflow-wrap: anywhere; margin-right: ${SPACE.xs}; }
  `,
});

const entityList = (entities) => html`
  ${entities.map((e) => html`<item-row .heading=${e.name || e.key} .icon=${ENTITY_ICONS[e.platform] || "shape-outline"} .detail=${t(e.platform.replace("_", " "))}></item-row>`)}
  <div class="muted hint">${t("Added to Home Assistant on the app's device.")}</div>`;

// --- shared components ---

const INPUT_TYPES = { password: "password", number: "number", email: "email", url: "url" };

// Labeled fields. A field is { key, label, type, value, required, hidden,
// placeholder, hint, mono, code, options }; `code`: a variable of an app; `type` is a HTML input type, boolean or
// select. A new `value` shows until the user changes the field.
component({
  id: "form-fields",
  properties: {
    fields: () => [],
    edits: () => ({}), // key -> what the user typed or chose
    invalid: () => new Set(),
    shown: () => new Set(), // the passwords to read
  },
  template: (el) => html`${el.fields.map((f) => (f.hidden ? nothing : el.field(f)))}`,
  methods: {
    field(f) {
      const value = this.value(f);
      if (f.type === "boolean") {
        return switchRow({ name: f.key, label: f.label, detail: f.hint, on: value === "true", code: f.code }, (on) => this.set(f.key, String(on)));
      }
      const shown = this.shown.has(f.key);
      const secret = f.code && f.type === "password";
      // the options come after the select: `selected` sets the first choice
      const input =
        f.type === "select"
          ? html`<select name=${f.key} aria-label=${f.label} .value=${value} @change=${(ev) => this.set(f.key, ev.target.value)}>
              ${f.options.map((o) => html`<option value=${o.value} ?selected=${o.value === value}>${o.label}</option>`)}</select>`
          : html`<input name=${f.key} aria-label=${f.label} type=${secret && shown ? "text" : INPUT_TYPES[f.type] || "text"} class="${f.mono ? "mono" : ""} ${this.invalid.has(f.key) ? "invalid" : ""}"
              placeholder=${f.placeholder || nothing} ?required=${f.required} .value=${value} @input=${(ev) => this.set(f.key, ev.target.value)}>`;
      const onShow = () => (this.shown = toggled(this.shown, f.key));
      return html`<labeled-field .label=${f.label} .code=${f.code ? f.key : ""} .required=${Boolean(f.required)} .hint=${f.hint}>${input}${secret ? showButton(shown, onShow) : nothing}</labeled-field>`;
    },

    value(f) {
      return this.edits[f.key] ?? String(f.value ?? "");
    },

    set(key, value) {
      this.edits = { ...this.edits, [key]: value };
      this.invalid = new Set([...this.invalid].filter((k) => k !== key));
      emit(this, "fields-changed", { key, value });
    },

    // the fields that are shown: {key: text}; switches are "true" or "false"
    values() {
      return Object.fromEntries(this.fields.filter((f) => !f.hidden).map((f) => [f.key, this.value(f)]));
    },

    // the fields whose value differs from the one they came with: {key: text}
    get changed() {
      return Object.fromEntries(this.fields.filter((f) => !f.hidden && this.value(f) !== String(f.value ?? "")).map((f) => [f.key, this.value(f)]));
    },

    // marks the required fields that are empty and focuses the first one
    validate() {
      const missing = this.fields.filter((f) => f.required && !f.hidden && f.type !== "boolean" && !this.value(f).trim()).map((f) => f.key);
      this.invalid = new Set(missing);
      if (missing.length) this.renderRoot.querySelector(`[name="${CSS.escape(missing[0])}"]`)?.focus();
      return !missing.length;
    },
  },
  style: `${DIALOG} :host { display: block; } :host([hidden]) { display: none; }`,
});

// the values that are set: an empty field is left to the app
const filledIn = (values) => Object.fromEntries(Object.entries(values).filter(([, value]) => value !== ""));

const variableField = (v, value = v.default) => ({ code: true, key: v.key, label: v.label || v.key, type: v.type, required: v.required && v.type !== "boolean", value: v.type === "boolean" ? String(value) === "true" : value });

// whether an optional service is on: an installed one, else what the app starts with
const isOn = (service) => Boolean(service.on ?? service.enabled);

// The variant of a service that is chosen: `variants` is {service: variant}, as
// "services-changed" gives it; else the one that runs, else the one for this host.
const chosenVariant = (service, variants) => {
  const name = variants[service.name] ?? service.variant ?? service.detected;
  return service.variants.find((v) => v.name === name);
};

// The services that run with these choices ({services, variants}): of one with
// variants the service of the chosen variant.
const runningServices = (services, chosen) =>
  services
    .filter((s) => !s.optional || (chosen.services[s.name] ?? isOn(s)))
    .map((s) => (s.variants ? chosenVariant(s, chosen.variants).service : s.name));

// the chosen variants that run: [service, variant]
const runningVariants = (services, chosen) => {
  const running = new Set(runningServices(services, chosen));
  return services.filter((s) => s.variants).map((s) => [s, chosenVariant(s, chosen.variants)]).filter(([, v]) => running.has(v.service));
};

// a chosen variant for a chip or GPU that this host doesn't have
const misfitNotes = (services, chosen) =>
  runningVariants(services, chosen)
    .filter(([, v]) => v.fits === false)
    .map(([s, v]) => html`<app-banner .kind=${"hold"} .icon=${"alert-outline"} .heading=${t("Not for this host")}>
      <div class="text">${rich("The {variant} variant of {name} is for {when}, which this host doesn't have. It may not start.", { variant: v.name, name: s.name, when: v.when.map((need) => html`${tag(need)} `) })}</div></app-banner>`);

// Services of an app, with what the app says about them and their variables,
// ports and folders; optional ones get a switch (`on`: installed, else `enabled`),
// or read-only an on or off chip. One with variants gets a list of them, and below
// it the slot with the service's name.
component({
  id: "service-list",
  properties: {
    services: () => [],
    readOnly: false,
    edits: () => ({}), // {service: on}
    picks: () => ({}), // {service: variant}
  },
  template: (el) => {
    // when some can be turned off, the others say that they can't
    const choices = el.services.some((s) => s.optional);
    return html`${el.services.map((s) => (s.variants ? el.group(s, choices) : el.row(s, choices)))}`;
  },
  methods: {
    row(s, choices) {
      const on = this.isOn(s);
      const needed = s.needed_by?.length ? t("Needed by {apps}", { apps: s.needed_by.join(", ") }) : "";
      const notes = [["Variable", s.envs], ["Port", s.ports], ["Folder", s.volumes]].flatMap(([kind, all]) => (all || []).map((i) => html`${t(kind)} ${tag(i.name)} ${i.description}`));
      const item = { name: s.name, detail: html`${tag(s.image)} ${needed}`, lines: [s.description, s.variant_description, ...notes], on };
      if (s.optional && !this.readOnly) return switchRow(item, (value) => this.set(s.name, value));
      const [kind, text] = s.optional ? (on ? ["ok", "On"] : ["off", "Off"]) : ["off", "always on"];
      return html`<item-row .heading=${item.name} .detail=${item.detail} .lines=${item.lines}>${s.optional || choices ? html`<app-chip .kind=${kind}>${t(text)}</app-chip>` : nothing}</item-row>`;
    },

    // a service and its variants: one service, whichever of them runs
    group(s, choices) {
      const chosen = chosenVariant(s, this.picks);
      const on = !s.optional || this.isOn(s);
      const about = on && chosen.description !== s.description ? chosen.description : "";
      const row = this.row({ ...s, image: chosen.image, variant_description: about }, choices);
      if (!on) return row;
      if (this.readOnly) return html`<div class="group">${row}<div class="muted">${t("Variant: {name}", { name: chosen.name })}</div></div>`;
      return html`<div class="group">${row}<div class="variant">
        <labeled-field .label=${t("Variant")}><select name=${`variant-${s.name}`} aria-label=${t("Variant of {name}", { name: s.name })} .value=${chosen.name} @change=${(ev) => this.pick(s.name, ev.target.value)}>
          ${s.variants.map((v) => html`<option value=${v.name} ?selected=${v === chosen}>${v.name}${v.name === s.detected ? ` · ${t("for this host")}` : ""}</option>`)}</select></labeled-field>
        <slot name=${s.name}></slot></div></div>`;
    },

    isOn(s) {
      return this.edits[s.name] ?? isOn(s);
    },

    set(name, on) {
      this.edits = { ...this.edits, [name]: on };
      emit(this, "services-changed", this.chosen());
    },

    pick(name, variant) {
      this.picks = { ...this.picks, [name]: variant };
      emit(this, "services-changed", this.chosen());
    },

    // the optional services ({service: on}) and the variants of those that run
    chosen() {
      const services = Object.fromEntries(this.services.filter((s) => s.optional).map((s) => [s.name, this.isOn(s)]));
      const variants = runningVariants(this.services, { services, variants: this.picks });
      return { services, variants: Object.fromEntries(variants.map(([s, v]) => [s.name, v.name])) };
    },
  },
  style: `
    ${DIALOG}
    :host { display: block; }
    .group { padding: ${SPACE.s} 0; }
    .group:first-child { padding-top: 0; }
    .group:last-child { padding-bottom: 0; }
    * + .group, .group + * { border-top: 1px solid var(--divider-color); }
    .group > :is(item-row, label.option) { padding: 0; }
    .variant { margin-top: ${SPACE.s}; padding-left: ${SPACE.m}; border-left: 2px solid var(--divider-color); }
  `,
});

// The services of an app, the optional ones with a switch, and the variables (fields
// with `services`) of those that are on; the same in the install and the settings dialog.
component({
  id: "service-settings",
  properties: {
    services: () => [],
    fields: () => [],
    chosen: () => ({ services: {}, variants: {} }), // once something is touched
  },
  template: (el) => {
    const running = new Set(runningServices(el.services, el.chosen));
    const fields = el.fields.map((f) => ({ ...f, hidden: !f.services.some((name) => running.has(name)) }));
    // those of one service with variants go below its list
    const groups = el.services.filter((s) => s.variants).map((s) => [s.name, new Set(s.variants.map((v) => v.service))]);
    const groupOf = (f) => groups.find(([, names]) => f.services.every((name) => names.has(name)))?.[0];
    const form = (name) => {
      const own = fields.filter((f) => groupOf(f) === name);
      return html`<form-fields slot=${name || nothing} ?hidden=${own.every((f) => f.hidden)} .fields=${own}></form-fields>`;
    };
    return html`
      <service-list .services=${el.services} @services-changed=${(ev) => (el.chosen = ev.detail)}>${groups.map(([name]) => form(name))}</service-list>
      ${form()}`;
  },
  methods: {
    get forms() {
      return [...this.renderRoot.querySelectorAll("form-fields")];
    },

    values() {
      return Object.assign({}, ...this.forms.map((form) => form.values()));
    },

    validate() {
      return this.forms.map((form) => form.validate()).every(Boolean);
    },
  },
  style: ":host { display: block; } form-fields { margin-top: 12px; }",
});

// The frame of every dialog: title, close button, a body that scrolls and a footer
// (slot "foot"). Opens when it is added to the page; "modal-closed" says it closed.
// While `saving` the fields are locked and it stays open.
component({
  id: "modal-dialog",
  properties: { heading: {}, wide: {}, saving: false },
  template: (el) => html`
    <dialog class=${el.wide ? "wide" : ""} @cancel=${(ev) => el.saving && ev.preventDefault()} @close=${el.onClose}>
      <div class="head"><div class="name grow">${el.heading}</div>${iconButton("close", "Close", () => el.close(), { disabled: el.saving })}</div>
      <div class="body" ?inert=${el.saving}><slot></slot></div>
      <div class="foot"><slot name="foot"></slot></div>
    </dialog>`,
  disconnected() {
    this.lockScroll(false);
  },
  methods: {
    firstUpdated() {
      this.dialog.showModal();
      this.lockScroll(true);
    },

    get dialog() {
      return this.renderRoot.querySelector("dialog");
    },

    close() {
      this.dialog.close();
    },

    onClose() {
      // a browser lets a page block Escape only once in a row
      if (this.saving && this.isConnected) this.dialog.showModal();
      else emit(this, "modal-closed");
    },

    // the page behind an open dialog stays where it is (the backdrop says it is
    // inactive); Home Assistant scrolls the document
    lockScroll(on) {
      for (const element of [document.documentElement, document.body]) element.style.overflow = on ? "hidden" : "";
    },
  },
  style: `
    ${BASE}
    dialog { border: none; border-radius: 16px; padding: 0; width: min(640px, calc(100vw - 32px));
      background: var(--card-background-color); color: var(--primary-text-color); box-shadow: 0 12px 48px rgba(0,0,0,.3); }
    dialog.wide { width: min(1000px, calc(100vw - 32px)); }
    dialog::backdrop { background: rgba(0,0,0,.5); }
    .head { display: flex; align-items: center; gap: ${SPACE.m}; padding: ${SPACE.l} ${SPACE.l} ${SPACE.xs}; }
    .head .name { ${TEXT.app} }
    .body { padding: ${SPACE.s} ${SPACE.l}; max-height: 70vh; overflow: auto; overscroll-behavior: contain; }
    .body[inert] { opacity: .6; }
    .foot { display: flex; gap: ${SPACE.s}; justify-content: flex-end; padding: ${SPACE.s} ${SPACE.l} ${SPACE.l}; }
  `,
});

// --- installed apps ---

// a job runs apart from its app: its own key, so the app stays usable meanwhile
const jobKey = (app, service) => `job:${app.key}:${service}`;

// a job: when it runs (its automation, made by the user's choice), how its last
// run went (its container), and Run now
component({
  id: "job-row",
  properties: { panel: {}, app: {}, job: {}, running: false, readOnly: false },
  template: (el) => {
    const { panel, app, job, running, readOnly } = el;
    const failure = job.last && job.last.exit_code !== 0;
    let dot = "";
    if (running) dot = "warn";
    else if (job.last) dot = failure ? "bad" : "ok";
    return html`
      <div class="container">
        <span class="dot ${dot}"></span>
        <div class="info">
          <div class="ellipsis">${icon("timer-outline")} <b>${job.service}</b> <span class="muted">${scheduleText(job.schedule)}</span></div>
          <div class="line">${el.lastRun()} ${el.schedule()}</div>
          ${failure && job.last.reason ? html`<div class="reason mono">${job.last.reason}</div>` : nothing}
        </div>
        <div class="tools">
          ${readOnly
            ? nothing
            : iconButton("play-circle-outline", t("Run {job} now", { job: job.service }), () => panel.act("run-job", { app, service: job.service }), { disabled: running, small: true })}
        </div>
      </div>`;
  },
  methods: {
    lastRun() {
      const { last } = this.job;
      if (this.running) return html`<app-chip .kind=${"busy"} .icon=${"progress-clock"}>${t("Running…")}</app-chip>`;
      if (!last) return html`<span class="muted">${t("Not run yet")}</span>`;
      const ok = last.exit_code === 0;
      const took = last.started && last.finished ? (new Date(last.finished) - new Date(last.started)) / 1000 : null;
      return html`<app-chip .kind=${ok ? "ok" : "bad"} .icon=${ok ? "check-circle" : "alert-circle"} title=${(!ok && last.reason) || nothing}>${ok ? t("OK") : t("Failed ({code})", { code: last.exit_code })}</app-chip>
        <span>${t("{time} ago", { time: since(last.finished) })} · ${seconds(took)}</span>`;
    },

    schedule() {
      const { panel, app, job, readOnly } = this;
      if (job.automation) {
        const off = job.automation_on === false;
        return html`<a class="chip-action" href=${`/config/automation/edit/${encodeURIComponent(job.automation_id)}`}
          title=${t("Change when it runs, and see its runs, in its automation")}><app-chip .kind=${off ? "off" : "info"} .icon=${"calendar-clock"}>${t(off ? "Schedule off" : "On a schedule")}</app-chip></a>`;
      }
      if (readOnly) return html`<app-chip>${t("On demand")}</app-chip>`;
      return html`<button class="chip-action" title=${t("Make an automation that runs it: {when}", { when: scheduleText(job.schedule || { at: "03:00" }) })}
        @click=${() => panel.act("schedule-job", { app, service: job.service })}><app-chip .icon=${"calendar-plus"}>${t("Schedule…")}</app-chip></button>`;
    },
  },
  style: `
    ${ROW}
    .info ha-icon { --mdc-icon-size: 16px; color: var(--secondary-text-color); vertical-align: -3px; }
  `,
});

component({
  id: "container-row",
  properties: { panel: {}, app: {}, container: {}, busy: false, readOnly: false },
  template: (el) => {
    const { panel, app, container: c, busy, readOnly } = el;
    const variant = app.variants?.[c.service];
    const [style, label] = containerStatus(c);
    const act = (action) => () => panel.act(action, { container: c.key });
    return html`
      <div class="container">
        <span class="dot ${style}" role="img" title=${t(label)} aria-label=${t(label)}></span>
        <div class="info">
          <div class="ellipsis"><b>${c.service ? serviceName(app, c.service) : c.name}</b>${variant ? html` <app-chip .kind=${"off"}>${variant.name}</app-chip>` : nothing} <span class="muted mono">${c.image}</span></div>
          <div class="line">
            <span>${t(label)}</span>
            ${el.usage()}
            ${c.restarts ? html`<span>${t("{n} restarts", { n: c.restarts })}</span>` : nothing}
            ${el.tracking()}
            ${el.versions()}
          </div>
          ${failed(c) && c.reason ? html`<div class="reason mono">${c.reason}</div>` : nothing}
        </div>
        <div class="tools">
          ${el.updateTools()}
          ${iconButton("text-box-outline", "Logs", act("container-logs"), { small: true })}
          ${readOnly || c.is_self ? nothing : iconButton("restart", "Restart", act("container-restart"), { disabled: busy, small: true })}
        </div>
      </div>`;
  },
  methods: {
    usage() {
      const c = this.container;
      if (c.state === "running") {
        return html`<span>${c.cpu == null ? "–" : `${c.cpu.toFixed(1)}%`} CPU</span>
          <span>${bytes(c.memory)}</span>
          <span>${t("up {time}", { time: since(c.started) })}</span>`;
      }
      return c.finished ? html`<span>${t("stopped {time} ago", { time: since(c.finished) })}</span>` : nothing;
    },

    tracking() {
      const { panel, app, container: c, readOnly } = this;
      if (!app.managed || readOnly || app.store || !c.service) return nothing;
      return html`<button class="chip-action" @click=${() => panel.act("track", { app, service: c.service })}
        title=${t(c.tracked ? "Updated with the app. Click to stop tracking." : "Not updated with the app. Click to track.")}>
        <app-chip .kind=${c.tracked ? "info" : "off"} .icon=${c.tracked ? "check" : "minus"}>${t(c.tracked ? "Tracked" : "Not tracked")}</app-chip></button>`;
    },

    // a newer version; for a store app also the user's image instead of the
    // store's, and a newer one upstream
    versions() {
      const c = this.container;
      return [
        c.latest ? html`<app-chip .kind=${c.required ? "warn" : "info"} .icon=${"arrow-up"}>${c.latest}${c.required ? ` ${t("required")}` : ""}</app-chip>` : nothing,
        c.held ? heldChip(c.held, "pin-outline") : nothing,
        c.upstream
          ? html`<app-chip .icon=${"information-outline"} title=${t("A newer image exists, but the app's store hasn't adopted it yet. It comes with a store update.")}>${t("{version} upstream", { version: c.upstream })}</app-chip>`
          : nothing,
      ];
    },

    // a store app changes as one package: its services are not updated alone
    updateTools() {
      const { panel, app, container: c, busy, readOnly } = this;
      if (!c.latest || c.tracked || readOnly || !app.editable || app.store) return nothing;
      const vars = { version: c.latest, service: c.service };
      const act = (action) => () => panel.act(action, { app, service: c.service, tag: c.latest });
      return [
        iconButton("skip-next-outline", t("Skip {version} of {service}", vars), act("skip-service"), { disabled: busy, small: true }),
        iconButton("arrow-up-bold-circle-outline", t("Update {service} to {version}", vars), act("update-service"), { disabled: busy, small: true }),
      ];
    },
  },
  style: ROW,
});

// An installed app: its state, what needs attention, and everything to manage it.
// The view keeps which cards are expanded and whose menu is open ("card-toggle",
// "card-menu").
component({
  id: "management-card",
  properties: {
    panel: {},
    app: {},
    busy: false,
    readOnly: false,
    expanded: false,
    menuOpen: false,
    sameName: false, // another app has this name: show the folder
    // services whose job this page started; a new list on each render of the view
    runningJobs: { value: () => [], hasChanged: (now, before) => String(now) !== String(before) },
    status: computed(({ app }) => appStatus(app)),
    steady: computed(({ app }) => steadyContainers(app)),
    isSelf: computed(({ app }) => app.containers.some((c) => c.is_self)),
  },
  connected() {
    // on the document: the menu's keys work wherever the focus is
    this.onKey = (ev) => this.menuOpen && this.menuKey(ev);
    this.onOutside = (ev) => {
      if (this.menuOpen && !ev.composedPath().includes(this.renderRoot.querySelector(".menu-wrap"))) this.toggleMenu(false);
    };
    document.addEventListener("keydown", this.onKey);
    document.addEventListener("click", this.onOutside);
  },
  disconnected() {
    document.removeEventListener("keydown", this.onKey);
    document.removeEventListener("click", this.onOutside);
  },
  template: (el) => {
    const { panel, app, busy, readOnly, expanded } = el;
    const [style, label] = el.status;
    const source = app.source || (app.source_removed ? t("a removed app store") : "");
    return html`
      <div class="card">
        <div class="section">
          <div class="row">
            ${app.icon ? html`<img class="app-icon" src=${app.icon} alt="">` : html`<div class="app-icon">${icon(el.isSelf ? "home-assistant" : app.compose ? "layers-outline" : "docker")}</div>`}
            <div class="grow">
              <div class="name">${app.name}${app.store && !app.web ? backgroundChip() : nothing}</div>
              <div class="muted ellipsis">${app.update?.installed || app.version || ""}${el.sameName
                ? html` · <span class="mono" title=${t("Folder")}>${app.key}</span>`
                : nothing}${source ? html` · <span title=${t("Installed from")}>${source}</span>` : nothing}</div>
            </div>
            <app-chip .kind=${style} .icon=${STATUS_ICONS[style] || "circle-outline"}>${t(label)}</app-chip>
          </div>
          ${el.progress()}${el.updateBanner()}${el.failure()}
          ${app.jobs?.length
            ? html`<div class="jobs">${app.jobs.map(
                (job) => html`<job-row .panel=${panel} .app=${app} .job=${job} .readOnly=${readOnly} .running=${job.running || el.runningJobs.includes(job.service)}></job-row>`,
              )}</div>`
            : nothing}
          ${el.metrics()}
        </div>
        <div class="section">
          <button class="containers-toggle ${expanded ? "open" : ""}" aria-expanded=${String(expanded)} @click=${() => emit(el, "card-toggle", app.key)}>
            ${icon("chevron-right")} ${t(app.containers.length === 1 ? "1 container" : "{n} containers", { n: app.containers.length })}
          </button>
          ${expanded
            ? app.containers.map((c) => html`<container-row .panel=${panel} .app=${app} .container=${c} .busy=${busy} .readOnly=${readOnly}></container-row>`)
            : nothing}
          ${app.entities && app.entity_devices?.length
            ? html`<a class="entities-link" href=${`/config/entities?device=${app.entity_devices.map(encodeURIComponent).join(",")}`}
                title=${t("Entities of the app and of the devices connected via it (MQTT)")}>${icon("shape-outline")}${t(app.entities === 1 ? "1 entity" : "{n} entities", { n: app.entities })}</a>`
            : nothing}
        </div>
        ${el.footer()}
      </div>`;
  },
  methods: {
    act(action) {
      return () => this.panel.act(action, { app: this.app });
    },

    progress() {
      const { busy, progress } = this.app;
      if (!busy) return nothing;
      return progress == null ? html`<progress></progress>` : html`<progress value=${progress} max="100"></progress>`;
    },

    updateBanner() {
      const { app, busy, readOnly } = this;
      const { update } = app;
      if (update?.blocked) {
        return html`<app-banner .kind=${"hold"} .icon=${"pause-circle-outline"}><div class="title">${t("Update on hold")}</div>
          <div class="muted">${update.blocked}</div>
          ${update.new_access?.length && !readOnly
            ? html`<button slot="actions" class="btn primary" ?disabled=${busy} @click=${this.act("allow-update")}>${t("Allow and update")}</button>`
            : nothing}</app-banner>`;
      }
      // while the app changes, a check can see it half updated: no banner then
      if (!app.busy && this.panel.hasUpdate(app)) {
        const { title, what } = this.updateText();
        return html`<app-banner .icon=${"arrow-up-circle-outline"}><div class="title">${title}</div><div class="muted">${what}</div>
          ${readOnly
            ? nothing
            : html`<button slot="actions" class="btn" ?disabled=${busy} title=${t("Hide this version until a newer one comes")} @click=${this.act("skip")}>${t("Skip")}</button>
                <button slot="actions" class="btn primary" ?disabled=${busy} @click=${this.act("update")}>${t("Update")}</button>`}</app-banner>`;
      }
      if (!update?.error) return nothing;
      return banner("alert-circle-outline", html`<div class="muted">${t("Update check failed: {error}", { error: update.error })}</div>`, "error");
    },

    updateText() {
      const { update } = this.app;
      const { installed, latest } = update;
      // the same app version in a new package (revision): what changes is in `what`
      const title = latest?.startsWith(`${installed} (package `)
        ? t("New revision of {version}", { version: installed })
        : t("Update available: {version}", { version: latest?.startsWith(`${installed} (+`) ? t("newer images") : latest });
      const n = update.changes.length;
      if (n || !update.store) return { title, what: t(n === 1 ? "1 service changes" : "{n} services change", { n }) };
      return { title, what: update.error ? t("Update check failed: {error}", { error: update.error }) : t("No new images, only the app's settings change") };
    },

    // why a container stopped with an error, and where to read more (a job's
    // failure is shown with the job)
    failure() {
      const broken = this.steady.find(failed);
      if (!broken) return nothing;
      return html`<app-banner .kind=${"error"} .icon=${"alert-circle-outline"}>
          <div class="title">${t("{name} stopped with exit code {code}", { name: broken.service ? serviceName(this.app, broken.service) : broken.name, code: broken.exit_code })}</div>
          ${broken.reason ? html`<div class="reason mono">${broken.reason}</div>` : nothing}
          <button slot="actions" class="btn" @click=${() => this.panel.act("container-logs", { container: broken.key })}>${t("Logs")}</button></app-banner>`;
    },

    metrics() {
      const { steady } = this;
      const sum = (key) => this.app.containers.reduce((total, c) => total + (c[key] || 0), 0);
      const started = steady.filter((c) => c.state === "running").map((c) => c.started).filter(Boolean).sort()[0];
      const finished = steady.map((c) => c.finished).filter(Boolean).sort().at(-1);
      if (started) {
        return html`<div class="metrics">
          <span class="metric" title="CPU">${icon("cpu-64-bit")}${sum("cpu").toFixed(1)}%</span>
          <span class="metric" title=${t("Memory")}>${icon("memory")}${bytes(sum("memory"))}</span>
          <span class="metric" title=${t("Up since")}>${icon("clock-outline")}${since(started)}</span>
        </div>`;
      }
      return finished ? html`<div class="metrics"><span class="metric">${icon("clock-outline")}${t("stopped {time} ago", { time: since(finished) })}</span></div>` : nothing;
    },

    footer() {
      const { app, busy, readOnly, steady } = this;
      const [style] = this.status;
      // a container in a restart loop counts as running: Stop ends the loop
      const up = steady.some((c) => c.state === "running" || c.state === "restarting");
      const stopped = style === "off" || (style === "bad" && !up);
      // the main actions with their names (hidden on narrow screens)
      const action = (name, iconName, text) =>
        html`<button class="act" ?disabled=${busy} title=${t(text)} aria-label=${t(text)} @click=${this.act(name)}>${icon(iconName)}<span class="label">${t(text)}</span></button>`;
      const power = stopped ? action("start", "play", "Start") : action("stop", "stop", "Stop");
      return html`<div class="section footer">
        ${app.web
          ? html`<a class="icon-btn" href=${webUrl(app.web)} target="_blank" rel="noopener" title=${t("Open web UI")} aria-label=${t("Open web UI")}>${icon("open-in-new")}</a>`
          : nothing}
        ${iconButton("text-box-outline", "Logs", this.act("logs"))}
        <span class="grow"></span>
        ${readOnly ? nothing : action("restart", "restart", "Restart")}
        ${readOnly || this.isSelf || !steady.length ? nothing : power}
        ${readOnly ? nothing : this.menu()}
      </div>`;
    },

    menu() {
      const open = this.menuOpen;
      const choose = (action) => () => {
        this.toggleMenu(false);
        this.panel.act(action, { app: this.app });
      };
      return html`<div class="menu-wrap">
        <button class="icon-btn" title=${t("More")} aria-label=${t("More")} aria-haspopup="menu" aria-expanded=${String(open)} ?disabled=${this.busy}
          @click=${() => this.toggleMenu(!open)}>${icon("dots-vertical")}</button>
        ${open
          ? html`<div class="menu" role="menu">${this.menuItems().map((item) =>
              item === "-" ? html`<hr>` : html`<button role="menuitem" class=${item[3] || ""} @click=${choose(item[0])}>${icon(item[1])}${t(item[2])}</button>`,
            )}</div>`
          : nothing}
      </div>`;
    },

    // grouped: about · configure · maintenance · danger
    menuItems() {
      const { app } = this;
      return [
        (app.store || app.described) && ["about", "information-outline", "About…"],
        "-",
        app.configurable && ["environment", "key-outline", "Variables & Passwords…"],
        app.configurable && ["volumes", "folder-multiple-outline", "Folders & volumes…"],
        app.managed && !app.store && ["update-rules", "tune-variant", "Update rules…"],
        ["settings", "cog-outline", "Settings…"],
        "-",
        app.compose && app.editable && ["recreate", "autorenew", "Recreate"],
        app.history?.length && app.editable && ["rollback", "history", "Roll back…"],
        "-",
        !this.isSelf && ["uninstall", "delete-outline", "Remove…", "danger"],
      ]
        .filter(Boolean)
        // no divider at the ends or twice in a row
        .filter((item, i, all) => item !== "-" || (i > 0 && i < all.length - 1 && all[i + 1] !== "-"));
    },

    toggleMenu(open) {
      emit(this, "card-menu", { key: this.app.key, open });
    },

    menuKey(ev) {
      if (ev.key === "Escape") {
        this.toggleMenu(false);
        this.renderRoot.querySelector(".menu-wrap > button").focus();
      } else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        const items = [...this.renderRoot.querySelectorAll("[role=menuitem]")];
        const at = items.indexOf(this.renderRoot.activeElement);
        const down = ev.key === "ArrowDown";
        // from outside the menu: its first or last item
        const next = at < 0 ? (down ? 0 : items.length - 1) : at + (down ? 1 : -1);
        items[(next + items.length) % items.length]?.focus();
        ev.preventDefault();
      }
    },

    // keyboard users land in the menu; arrows move, Escape closes
    updated(changed) {
      if (changed.has("menuOpen") && this.menuOpen) this.renderRoot.querySelector("[role=menuitem]")?.focus();
    },
  },
  style: `
    ${BASE}
    ${REASON}
    progress { width: 100%; height: 4px; margin-top: 12px; accent-color: var(--primary-color); }
    .jobs { margin-top: 8px; }
    job-row:first-of-type, container-row:first-of-type { margin-top: 8px; }
    .metrics { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
    .metric { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; padding: 4px 10px;
      border-radius: 8px; background: var(--secondary-background-color); }
    .metric ha-icon { --mdc-icon-size: 16px; color: var(--secondary-text-color); }
    .containers-toggle { display: flex; align-items: center; gap: 6px; width: 100%; padding: 0; border: none;
      background: none; font: inherit; font-size: 13px; color: var(--secondary-text-color); cursor: pointer; }
    .containers-toggle ha-icon { --mdc-icon-size: 18px; transition: transform .15s; }
    .containers-toggle.open ha-icon { transform: rotate(90deg); }
    .entities-link { display: inline-flex; align-items: center; gap: 6px; margin-top: 8px; font-size: 13px; text-decoration: none; }
    .entities-link ha-icon { --mdc-icon-size: 16px; }

    .footer { display: flex; align-items: center; gap: 4px; }
    /* an action with its name next to the icon; the name hides on narrow screens */
    .act { display: inline-flex; align-items: center; gap: 6px; height: 36px; padding: 0 10px; border-radius: 18px; border: none;
      background: transparent; color: var(--secondary-text-color); font: inherit; font-size: 14px; cursor: pointer; white-space: nowrap; }
    .act:hover:not(:disabled) { background: var(--secondary-background-color); color: var(--primary-text-color); }
    .act ha-icon { --mdc-icon-size: 20px; }
    .menu-wrap { position: relative; }
    .menu { position: absolute; right: 0; bottom: 40px; z-index: 5; min-width: 200px; padding: 6px 0;
      background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 10px;
      box-shadow: 0 6px 24px rgba(0,0,0,.18); }
    .menu button { display: flex; align-items: center; gap: 12px; width: 100%; padding: 10px 16px; border: none; background: none;
      font: inherit; font-size: 14px; color: inherit; cursor: pointer; text-align: left; white-space: nowrap; }
    .menu button:hover:not(:disabled) { background: var(--secondary-background-color); }
    .menu button ha-icon { --mdc-icon-size: 20px; color: var(--secondary-text-color); }
    .menu button.danger, .menu button.danger ha-icon { color: var(--error-color, #db4437); }
    .menu hr { border: none; border-top: 1px solid var(--divider-color); margin: 6px 0; }
    @media (max-width: 600px) {
      .act { height: 44px; padding: 0 12px; } .act .label { display: none; }
    }
  `,
});

// what the user chose in a view, kept while another tab is open
const kept = { expanded: new Set(), chosen: { category: "", repo: "", installedOnly: false } };

component({
  id: "apps-view",
  properties: {
    panel: {},
    state: {},
    pending: () => new Set(),
    filter: "",
    menu: null, // the app whose menu is open
  },
  template: (el) => {
    const { panel, state, pending, menu } = el;
    const filter = el.filter.toLowerCase();
    const apps = state.apps.filter((a) => !filter || a.name.toLowerCase().includes(filter));
    const updates = state.apps.filter((a) => panel.hasUpdate(a)).length;
    const unmounted = state.mounted && state.apps.some((a) => a.compose) && !state.apps.some((a) => a.editable);
    const folder = html`<code>${state.apps_root}</code>`;
    return html`
      ${state.read_only ? notice("information-outline", t("Read-only mode: actions are turned off in the integration options.")) : nothing}
      ${unmounted ? notice("information-outline", rich("The apps folder isn't mounted into Home Assistant, so updates are off. Mount {folder} at the same path.", { folder })) : nothing}
      <div class="tiles">
        ${tile(state.apps.length, "Apps")}
        ${tile(html`${state.host.running}<span class="muted"> / ${state.host.containers}</span>`, "Running")}
        ${tile(updates, "Updates", updates > 0)}
        ${tile(bytes(reclaimable(state.disk)), "Reclaimable")}
      </div>
      <div class="toolbar">
        <input id="filter" placeholder=${t("Search apps")} .value=${el.filter} @input=${(ev) => (el.filter = ev.target.value)}>
        <button class="btn" ?disabled=${pending.has("check-updates")} @click=${() => panel.act("check-updates")}>${icon("refresh")} ${t("Check for updates")}</button>
      </div>
      <div class="grid" @card-toggle=${el.onToggle} @card-menu=${el.onMenu}>${apps.map(
        (app) => html`<management-card
          .panel=${panel}
          .app=${app}
          .busy=${panel.isBusy(app)}
          .readOnly=${Boolean(state.read_only)}
          .expanded=${kept.expanded.has(app.key)}
          .menuOpen=${menu === app.key}
          .sameName=${state.apps.some((a) => a !== app && a.name === app.name)}
          .runningJobs=${(app.jobs || []).map((j) => j.service).filter((service) => pending.has(jobKey(app, service)))}
        ></management-card>`,
      )}${apps.length ? nothing : html`<div class="empty">${t("No apps")}</div>`}</div>`;
  },
  methods: {
    onToggle({ detail: key }) {
      if (!kept.expanded.delete(key)) kept.expanded.add(key);
      this.requestUpdate();
    },

    // a click elsewhere closes a menu: not the one this click has just opened
    onMenu({ detail: { key, open } }) {
      if (open) this.menu = key;
      else if (this.menu === key) this.menu = null;
    },
  },
  style: VIEW,
});

// --- store ---

// an app of a store
component({
  id: "app-card",
  properties: { panel: {}, app: {}, repository: "", arch: "", readOnly: false },
  template: (el) => {
    const { app, repository } = el;
    return html`
      <div class="card"><div class="section">
        <div class="row">${app.icon ? html`<img class="app-icon" loading="lazy" src=${app.icon} alt="">` : html`<div class="app-icon">${icon("package-variant")}</div>`}
          <div class="grow"><div class="name">${app.name}${app.background ? backgroundChip() : nothing}</div>
          <div class="muted ellipsis">${app.version} · ${repository}</div>
          <div class="ellipsis"><code class="app-id" title=${t("App ID")}>${app.app_id}</code></div></div>
          ${el.action()}
        </div>
        <div class="muted hint">${app.tagline}</div>
      </div></div>`;
  },
  methods: {
    action() {
      const { panel, app } = this;
      if (app.installed) return html`<app-chip .kind=${"ok"} .icon=${"check"} title=${app.installed}>${t("Installed|app")}</app-chip>`;
      if (app.installing) return html`<app-chip .kind=${"busy"} .icon=${"progress-download"}>${t("Installing…")}</app-chip>`;
      if (!app.supported) return html`<app-chip>${t("Not for {arch}", { arch: this.arch || t("this CPU") })}</app-chip>`;
      if (this.readOnly) return nothing;
      return html`<button class="btn primary" @click=${() => panel.act("install", { store: app.id })}>${t("Install")}</button>`;
    },
  },
  style: `
    ${BASE}
    /* store cards of a row have the same height */
    .card { height: 100%; }
    .app-id { font-size: 11px; padding: 1px 6px; border-radius: 4px; background: var(--secondary-background-color); color: var(--secondary-text-color); }
  `,
});

component({
  id: "store-view",
  properties: {
    panel: {},
    state: {},
    store: {},
    pending: () => new Set(),
    filter: "",
    shown: STORE_PAGE,
    chosen: () => kept.chosen, // the filters: { category, repo, installedOnly }
    // a removed repository counts as "all"
    repo: computed(({ store, chosen }) => (store.repositories.some((r) => r.id === chosen.repo) ? chosen.repo : "")),
    inRepo: computed(({ store, repo }) => store.apps.filter((a) => !repo || a.repo_id === repo)),
    // stores spell categories differently ("media", "Media"): one entry, capitalized
    categories: computed(({ inRepo }) => {
      const labels = new Map();
      for (const c of inRepo.flatMap((a) => a.categories)) {
        const key = c.toLowerCase();
        if (!labels.has(key) || labels.get(key) === key) labels.set(key, c);
      }
      return [...labels].sort(([a], [b]) => a.localeCompare(b));
    }),
    // a category the chosen repository doesn't have counts as "all"
    category: computed(({ categories, chosen }) => (categories.some(([key]) => key === chosen.category) ? chosen.category : "")),
    apps: computed(({ inRepo, category, filter, chosen }) => {
      const text = filter.toLowerCase();
      return inRepo.filter(
        (a) =>
          (!text || a.name.toLowerCase().includes(text) || (a.tagline || "").toLowerCase().includes(text)) &&
          (!category || a.categories.some((c) => c.toLowerCase() === category)) &&
          (!chosen.installedOnly || a.installed),
      );
    }),
  },
  template: (el) => {
    const { panel, state, store, pending, shown, chosen, inRepo, repo, categories, category, apps } = el;
    if (!store.repositories.length) {
      const link = html`<a href="/config/integrations/integration/${DOMAIN}">${rich("Settings › Devices &amp; services › Docker Apps")}</a>`;
      return html`<div class="empty">${icon("store-outline")}<p>${t("No app stores yet.")}</p>
        <p>${rich("Add one in {link} › <b>Add app store</b>.", { link })}</p></div>`;
    }
    return html`
      ${store.repositories.filter((r) => r.error).map((r) => notice("alert-outline", `${r.name}: ${r.error}`))}
      <div class="toolbar">
        <input id="filter" placeholder=${t("Search {n} apps", { n: inRepo.length })} .value=${el.filter} @input=${el.onFilter}>
        ${store.repositories.length > 1 ? el.select("repo", repo, [["", t("All app stores")], ...store.repositories.map((r) => [r.id, r.name])]) : nothing}
        ${el.select("category", category, [["", t("All categories")], ...categories.map(([key, label]) => [key, label[0].toUpperCase() + label.slice(1)])])}
        <button class="filter-chip ${chosen.installedOnly ? "on" : ""}" aria-pressed=${String(chosen.installedOnly)} @click=${() => el.choose("installedOnly", !chosen.installedOnly)}>
          ${icon(chosen.installedOnly ? "check" : "filter-variant")}${t("Installed")} <span class="count">${inRepo.filter((a) => a.installed).length}</span></button>
        <button class="btn" ?disabled=${pending.has("refresh-store")} @click=${() => panel.act("refresh-store")}>${icon("refresh")} ${t("Refresh")}</button>
      </div>
      <div class="grid">${apps.slice(0, shown).map(
        (app) => html`<app-card
          .panel=${panel}
          .app=${app}
          .repository=${store.repositories.find((r) => r.id === app.repo_id)?.name || ""}
          .arch=${state?.host?.arch || ""}
          .readOnly=${Boolean(state?.read_only)}
        ></app-card>`,
      )}${apps.length ? nothing : html`<div class="empty">${t("No apps found")}</div>`}</div>
      ${apps.length > shown
        ? html`<div class="empty"><button class="btn" @click=${() => (el.shown += STORE_PAGE)}>${t("Show more ({n} left)", { n: apps.length - shown })}</button></div>`
        : nothing}`;
  },
  methods: {
    onFilter(ev) {
      this.filter = ev.target.value;
      this.shown = STORE_PAGE;
    },

    choose(name, value) {
      kept.chosen = { ...this.chosen, [name]: value };
      this.chosen = kept.chosen;
      this.shown = STORE_PAGE;
    },

    select(name, value, options) {
      return html`<select id=${name} .value=${value} @change=${(ev) => this.choose(name, ev.target.value)}>
        ${options.map(([key, label]) => html`<option value=${key} ?selected=${key === value}>${label}</option>`)}</select>`;
    },
  },
  style: `
    ${VIEW}
    .grid { align-items: stretch; }
    .filter-chip { display: inline-flex; align-items: center; gap: 6px; height: 36px; padding: 0 12px; border-radius: 18px; cursor: pointer;
      font: inherit; font-size: 14px; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); }
    .filter-chip ha-icon { --mdc-icon-size: 18px; color: var(--secondary-text-color); }
    .filter-chip.on { background: rgba(var(--rgb-primary-color, 3,169,244), .12); border-color: var(--primary-color);
      color: color-mix(in srgb, var(--primary-color) 60%, var(--primary-text-color)); }
    .filter-chip.on ha-icon { color: inherit; }
    .filter-chip .count { font-size: 12px; color: var(--secondary-text-color); }
    @media (max-width: 600px) { .filter-chip { height: 44px; } }
  `,
});

// --- images & volumes ---

component({
  id: "resource-table",
  properties: {
    heading: "",
    columns: () => [],
    rows: () => [], // cells; the first one is a name
  },
  template: ({ heading, columns, rows }) => html`
    <div class="card"><div class="section"><div class="name">${t(heading)}</div></div>
      <div class="scroll"><table><tbody><tr>${columns.map((c) => html`<th>${t(c)}</th>`)}</tr>
        ${rows.map((cells) => html`<tr>${cells.map((cell, i) => html`<td class=${i ? "" : "mono"}>${cell}</td>`)}</tr>`)}</tbody></table></div></div>`,
  style: `${BASE}${TABLE}`,
});

component({
  id: "resources-view",
  properties: { panel: {}, state: {}, resources: {}, pruning: false },
  template: ({ panel, state, resources, pruning }) => {
    const disk = state?.disk;
    const images = [...resources.images]
      .sort((a, b) => b.size - a.size)
      .map((i) => [
        i.tags.join(", ") || i.id.slice(7, 19),
        bytes(i.size),
        i.created ? new Date(i.created * 1000).toLocaleDateString() : "–",
        html`<app-chip .kind=${i.in_use ? "ok" : "off"}>${t(i.in_use ? "in use" : "unused")}</app-chip>`,
      ]);
    const owned = (items) => items.map((i) => [i.name, i.project || "–", i.driver]);
    const OWNED = ["Name", "App", "Driver"];
    return html`
      <div class="tiles">
        ${tile(bytes(disk?.images_size), t("Images · {n} unused", { n: disk?.images_unused ?? "–" }))}
        ${tile(bytes(disk?.volumes_size), t("Volumes · {n} unused", { n: disk?.volumes_unused ?? "–" }))}
        ${tile(bytes(disk?.build_cache_size), "Build cache")}
        ${tile(bytes(reclaimable(disk)), "Reclaimable", true)}
      </div>
      ${state?.read_only
        ? nothing
        : html`<div class="toolbar">
            <button class="btn" ?disabled=${pruning} @click=${() => panel.act("cleanup")}>${icon("broom")} ${t(pruning ? "Removing…" : "Clean up…")}</button>
          </div>`}
      <resource-table .heading=${"Images"} .columns=${["Tag", "Size", "Created", "Used"]} .rows=${images}></resource-table>
      <resource-table .heading=${"Volumes"} .columns=${OWNED} .rows=${owned(resources.volumes)}></resource-table>
      <resource-table .heading=${"Networks"} .columns=${OWNED} .rows=${owned(resources.networks)}></resource-table>`;
  },
  style: `${VIEW} resource-table + resource-table { margin-top: 16px; }`,
});

// --- dialogs ---
// Each is a component around <modal-dialog>, opened with panel.openDialog(id,
// properties), which resolves with what close() got; null when it was cancelled.

const dialogMethods = {
  async close(result = null) {
    this.result = result;
    // the frame has to know that a save is over
    await this.updateComplete;
    this.renderRoot.querySelector("modal-dialog").close();
  },

  // runs the work with the dialog locked; closes it on success, and leaves it open
  // (unlocked) when the work fails. The lists load again either way.
  async save(work, message) {
    this.saving = true;
    try {
      await work();
      this.saving = false;
      this.panel.toast(message);
      await this.close(true);
    } catch (err) {
      this.saving = false;
      this.panel.showError(err);
    }
    this.panel.load();
  },

  form(id) {
    return this.renderRoot.getElementById(id);
  },

  // brings a message that just came up into view
  async scrollTo(selector) {
    await this.updateComplete;
    const message = this.renderRoot.querySelector(selector);
    await message.updateComplete; // it has its height then
    message.scrollIntoView({ block: "nearest" });
  },
};

// A dialog: a component whose `template` is what is in the frame, and `heading` its
// title, both from the element. The frame locks the fields and stays open while it saves.
const dialog = ({ heading, template, wide = false, properties, methods = {}, style = DIALOG, ...others }) =>
  component({
    ...others,
    properties: { panel: {}, app: {}, saving: false, ...properties },
    template: (el) => html`<modal-dialog .heading=${heading(el)} .wide=${wide} .saving=${el.saving}>${template(el)}</modal-dialog>`,
    methods: Object.defineProperties({ ...dialogMethods }, Object.getOwnPropertyDescriptors(methods)),
    style,
  });

const changes = (n) => (n ? html`<span slot="foot" class="count">${t(n === 1 ? "1 change" : "{n} changes", { n })}</span>` : nothing);

// Cancel and one action button, which says so while the dialog saves
const dialogFooter = (dialog, label, onClick, { style = "primary", disabled = false, saving = "Saving…" } = {}) => html`
  <button slot="foot" class="btn" ?disabled=${dialog.saving} @click=${() => dialog.close()}>${t("Cancel")}</button>
  <button slot="foot" class="btn ${style}" ?disabled=${disabled || dialog.saving} @click=${onClick}>${dialog.saving ? t(saving) : label}</button>`;

// for a dialog that edits: `count` is how many changes it has; Save needs one
const saveFooter = (dialog) => html`${changes(dialog.count)}${dialogFooter(dialog, t("Save"), dialog.submit, { disabled: !(dialog.dirty ?? dialog.count > 0) })}`;

// what saving does, in the dialogs that change compose.override.yaml
const saveNote = () => html`<div class="notes"><app-banner .icon=${"information-outline"} .heading=${t("When you save")}>
  <div class="text">${rich("The changed containers are created again. Your changes are kept in <code>compose.override.yaml</code>, so they stay after updates.")}</div></app-banner></div>`;

const closeFooter = (dialog) => html`<button slot="foot" class="btn primary" @click=${() => dialog.close()}>${t("Close")}</button>`;

// a question; true on the action button
dialog({
  id: "question-dialog",
  heading: ({ heading }) => heading,
  properties: { heading: "", text: "", label: "" },
  template: (el) => html`
    <div class="text">${el.text}</div>
    ${dialogFooter(el, el.label, () => el.close(true))}`,
});

// what an update changes; true on Update
dialog({
  id: "update-dialog",
  heading: ({ app }) => t("Update {name}", { name: app.name }),
  template: (el) => {
    const { app } = el;
    const { update } = app;
    return html`
      <div class="versions"><span class="from mono">${update.installed}</span>${icon("arrow-right")}<span class="to mono">${update.latest}</span></div>
      ${update.store ? el.releaseNotes() : nothing}
      ${update.changes.length ? el.changes() : nothing}
      ${update.kept.length ? el.kept() : nothing}
      ${app.dependents?.length
        ? banner("link-variant", t("{apps} require this app: they stop during the update and start again after it.", { apps: app.dependents.join(", ") }), "hold")
        : nothing}
      ${app.containers.some((c) => c.is_self)
        ? html`<div class="muted">${t("Home Assistant restarts on the new version; this page reconnects in about a minute.")}</div>`
        : nothing}
      ${dialogFooter(el, html`${icon("arrow-up")} ${t("Update")}`, () => el.close(true))}`;
  },
  methods: {
    releaseNotes() {
      const { release_notes: notes, homepage } = this.app.update;
      const link = homepage
        ? html` <a href=${homepage} target="_blank" rel="noopener noreferrer">${t("Open the app's web page")} ${icon("open-in-new")}</a>`
        : nothing;
      return html`<h3>${t("Release notes")}</h3>
        ${notes ? html`<div class="md">${markdown(notes)}</div>` : html`<div class="muted">${t("No release notes for this update.")}${link}</div>`}`;
    },

    changes() {
      return html`<h3>${t("What changes")}</h3><div class="scroll"><table><tbody>
        <tr><th>${t("Service")}</th><th>${t("Now")}</th><th></th><th>${t("New")}</th></tr>
        ${this.app.update.changes.map(
          (s) => html`<tr><td><b>${serviceText(this.app, s.service)}</b>${s.required ? html` <app-chip .kind=${"warn"}>${t("required")}</app-chip>` : nothing}${s.held ? html` ${heldChip(s.held)}` : nothing}<div class="muted mono">${s.image}</div></td>
            <td class="mono">${s.current}</td><td>→</td><td class="mono to"><b>${s.latest}</b></td></tr>`,
        )}</tbody></table></div>`;
    },

    kept() {
      return html`<h3>${t("Stays as it is")}</h3>${list(
        this.app.update.kept.map(
          (s) => html`<b>${serviceText(this.app, s.service)}</b> <span class="muted mono">${s.image}</span>${s.held ? html` ${heldChip(s.held)}` : nothing}${s.latest
            ? html` <app-chip .kind=${"info"}>${t("{version} available", { version: s.latest })}</app-chip>`
            : nothing}`,
        ),
      )}`;
    },
  },
  style: `${DIALOG}${TABLE}`,
});

// the version to go back to
dialog({
  id: "rollback-dialog",
  heading: ({ app }) => t("Roll back {name}", { name: app.name }),
  template: (el) => html`
    <div class="muted">${t("Bring back the compose files of an earlier version. Its data is not rolled back: if the newer version already changed it (for example a database upgrade), the earlier version may not start.")}</div>
    <form-fields id="fields" .fields=${[
      { key: "version", label: t("Version"), type: "select", value: el.app.history[0], options: el.app.history.map((v) => ({ value: v, label: v })) },
    ]}></form-fields>
    ${dialogFooter(el, t("Roll back"), () => el.close(el.form("fields").values().version))}`,
});

// { remove_data } on Remove
dialog({
  id: "uninstall-dialog",
  heading: ({ app }) => t("Remove {name}?", { name: app.name }),
  properties: { folders: () => [], removeData: false },
  template: (el) => {
    const { app, folders, removeData } = el;
    return html`
      <div class="text">${t("The containers and networks of the app are removed.")}${requiredBy(app)}</div>
      ${app.store
        ? html`<label class="toggle"><input type="checkbox" name="remove-data" .checked=${removeData} @change=${(ev) => (el.removeData = ev.target.checked)}> ${t("Also delete the app folder and its data")}</label>`
        : html`<div class="muted hint">${rich("The compose files and volumes stay, so it can be started again with <code>docker compose up -d</code>.")}</div>`}
      ${removeData
        ? banner("alert-outline", html`<div class="text">${t("These folders are deleted. This can't be undone:")} ${list(folders.map((f) => html`<code>${f}</code>`))}</div>`, "error")
        : nothing}
      ${
        // red only when data is deleted, with the folders named
        dialogFooter(el, t("Remove"), () => el.close({ remove_data: removeData }), { style: removeData ? "primary danger" : "primary" })
      }`;
  },
});

const CLEANUP = [
  ["containers", "Stopped containers, except stopped apps"],
  ["containers_apps", "Also stopped apps"],
  ["images", "Dangling images"],
  ["images_unused", "All unused images", "images_reclaimable"],
  ["volumes", "Unused volumes", "volumes_reclaimable"],
  ["networks", "Unused networks"],
  ["build_cache", "Build cache", "build_cache_size"],
];

// what to remove, with the space each frees where Docker knows it; the prune kinds
dialog({
  id: "cleanup-dialog",
  heading: () => t("Clean up"),
  properties: { disk: () => ({}), kinds: () => new Set(["images"]) },
  template: (el) => html`
    ${CLEANUP.map(
      ([kind, text, size]) => html`<label class="toggle"><input type="checkbox" name=${kind} .checked=${el.kinds.has(kind)} @change=${() => (el.kinds = toggled(el.kinds, kind))}>
        <span class="text">${t(text)}</span>${el.disk[size] ? html`<span class="size">${bytes(el.disk[size])}</span>` : nothing}</label>`,
    )}
    <div class="muted hint">${t("Volumes that a container uses, running or stopped, stay. So do the volumes of installed apps without containers. This can't be undone.")}</div>
    ${dialogFooter(el, t("Remove"), el.submit, { style: "primary danger" })}`,
  methods: {
    submit() {
      const chosen = CLEANUP.map(([kind]) => kind).filter((kind) => this.kinds.has(kind));
      // "also stopped apps" is the containers prune that includes them
      this.close(chosen.filter((kind) => kind !== "containers" || !this.kinds.has("containers_apps")));
    },
  },
  style: `
    ${DIALOG}
    .text { flex: 1; }
    .size { color: var(--secondary-text-color); font-size: 13px; padding-left: 12px; }
  `,
});

dialog({
  id: "update-rules-dialog",
  heading: () => t("Update rules"),
  properties: { changed: () => ({}) }, // part -> its changed fields
  template: (el) => {
    const { app } = el;
    const form = (id, fields) => html`<form-fields id=${id} .fields=${fields} @fields-changed=${(ev) => (el.changed = { ...el.changed, [id]: ev.currentTarget.changed })}></form-fields>`;
    return html`
      <app-head .small=${true} .app=${app}></app-head>
      ${section("tag-outline", t("Versions"), form("versions", [
        { key: "include", label: t("Only tags matching (regular expression)"), value: app.include, mono: true },
        { key: "exclude", label: t("Ignore tags matching (regular expression)"), value: app.exclude, mono: true },
        { key: "allow_db_minor", label: t("Allow database minor updates"), hint: t("A new major version always waits for you."), type: "boolean", value: Boolean(app.allow_db_minor) },
      ]))}
      ${section("source-branch", t("Upstream"), form("upstream", [
        {
          key: "upstream",
          label: t("Upstream compose URL (optional)"),
          value: app.upstream,
          placeholder: "https://github.com/org/app/releases/download/{version}/docker-compose.yml",
          hint: rich("With <code>&#123;version&#125;</code>. Services the new version needs (for example a newer cache) are then updated with the app. A new database major version puts the update on hold."),
        },
      ]))}
      ${saveFooter(el)}`;
  },
  methods: {
    get count() {
      return Object.values(this.changed).reduce((sum, fields) => sum + Object.keys(fields).length, 0);
    },

    submit() {
      const { allow_db_minor: minor, ...values } = { ...this.form("versions").values(), ...this.form("upstream").values() };
      this.close({ ...values, allow_db_minor: minor === "true" });
    },
  },
});

const DESCRIPTION_PX = 60; // three lines; a longer description folds

// The top of the install and the about dialog: what the app is, where it comes from,
// its links, description and notes. `unlisted`: its store no longer has it. `small`:
// only the icon, name and version, for the dialogs that change an app.
component({
  id: "app-head",
  properties: { app: {}, small: false, open: false, long: false },
  template: (el) => {
    const { app, open, long, small } = el;
    const version = app.version && t("Version {version}", { version: app.version });
    const head = html`<div class="head ${small ? "small" : ""}">
        ${app.icon ? html`<img class="app-icon" src=${app.icon} alt="">` : html`<div class="app-icon">${icon("layers-outline")}</div>`}
        <div class="grow"><div class="title">${app.name}${app.background ? backgroundChip() : nothing}</div>
          ${small ? html`<div class="muted">${version}</div>` : app.tagline ? html`<div class="muted">${app.tagline}</div>` : nothing}</div>
      </div>`;
    if (small) return head;
    const link = (url, name, label) => (url ? html`<a class="link-chip" href=${url} target="_blank" rel="noopener">${icon(name)}${t(label)}</a>` : nothing);
    const facts = [version, ...(app.categories || []), app.author, app.repository].filter(Boolean);
    const links = [
      app.web ? link(webUrl(app.web), "open-in-new", "Open app") : nothing,
      link(app.website, "web", "Website"),
      link(app.project, "source-branch", "Source code"),
      link(app.repository_url, "store-outline", "App store"),
    ].filter((l) => l !== nothing);
    return html`
      ${head}
      ${facts.length ? html`<div class="facts">${facts.map((fact) => html`<span>${fact}</span>`)}</div>` : nothing}
      ${links.length ? html`<div class="links">${links}</div>` : nothing}
      ${app.unlisted ? html`<div class="muted">${t("The store no longer lists this app, so its description is not available.")}</div>` : nothing}
      <div class="description ${open ? "open" : ""}"><div class="text">${app.description && app.description !== app.tagline ? markdown(app.description) : nothing}</div></div>
      ${long ? html`<button class="more" aria-expanded=${String(open)} @click=${() => (el.open = !open)}>${t(open ? "Show less" : "Show more")}</button>` : nothing}
      ${app.tips ? html`<app-banner .icon=${"information-outline"} .heading=${t("Tips")}><div class="text">${markdown(app.tips)}</div></app-banner>` : nothing}`;
  },
  disconnected() {
    this.sizes?.disconnect();
  },
  methods: {
    // markdown gets its height later
    firstUpdated() {
      const text = this.renderRoot.querySelector(".description > .text");
      if (!text) return;
      this.sizes = new ResizeObserver(() => (this.long = text.offsetHeight > DESCRIPTION_PX));
      this.sizes.observe(text);
    },
  },
  style: `
    ${BASE}
    :host { display: block; }
    .head { display: flex; gap: ${SPACE.l}; align-items: center; }
    .app-icon { width: 64px; height: 64px; border-radius: 14px; }
    .app-icon ha-icon { --mdc-icon-size: 36px; }
    .title { ${TEXT.app} overflow-wrap: anywhere; }
    .title app-chip { margin-left: ${SPACE.s}; vertical-align: middle; }
    /* as on the app card */
    .small { gap: ${SPACE.m}; }
    .small .app-icon { width: 44px; height: 44px; border-radius: 10px; }
    .small .app-icon ha-icon { --mdc-icon-size: 26px; }
    .small .title { ${TEXT.title} }
    .facts { display: flex; flex-wrap: wrap; margin-top: ${SPACE.m}; ${TEXT.small} color: var(--secondary-text-color); }
    .facts span + span::before { content: "|"; margin: 0 ${SPACE.s}; color: var(--divider-color); }
    .links { display: flex; flex-wrap: wrap; gap: ${SPACE.s}; margin: ${SPACE.m} 0; }
    .link-chip { display: inline-flex; align-items: center; gap: ${SPACE.xs}; padding: ${SPACE.xs} ${SPACE.m}; border-radius: 16px; ${TEXT.body}
      text-decoration: none; border: 1px solid var(--divider-color); color: var(--primary-color); }
    .link-chip:hover { background: var(--secondary-background-color); }
    .link-chip ha-icon { --mdc-icon-size: 18px; }
    .description { max-height: ${DESCRIPTION_PX}px; overflow: hidden; }
    .description.open { max-height: none; }
    app-banner { margin-top: ${BLOCK_GAP}; }
    .text { overflow-wrap: anywhere; }
    .more { border: none; background: none; padding: 0; font-family: inherit; ${TEXT.body} color: var(--primary-color); cursor: pointer; }
  `,
});

dialog({
  id: "about-dialog",
  heading: () => t("About"),
  properties: { info: {} },
  template: (el) => {
    const { app, info } = el;
    const head = {
      ...info,
      name: app.name,
      icon: app.icon,
      version: app.version,
      web: app.web,
      background: app.store && !app.web,
      repository: info.repository || (info.repository_removed ? t("a removed app store") : ""),
      unlisted: !info.listed && Boolean(info.repository || info.repository_removed),
    };
    return html`
      <app-head .app=${head}></app-head>
      ${info.services.length
        ? section("layers-outline", t("Services · {n}", { n: info.services.length }), html`<service-list .services=${info.services} .readOnly=${true}></service-list>`)
        : nothing}
      ${info.entities.length ? section("shape-outline", t("Entities · {n}", { n: info.entities.length }), html`<div>${entityList(info.entities)}</div>`) : nothing}
      <div class="notes">
        ${info.requires.length || info.mqtt
          ? html`<requirement-list .panel=${el.panel} .which=${{ app: app.key }} .requires=${info.requires} .mqtt=${info.mqtt}></requirement-list>`
          : nothing}
        ${portsNote(info.ports, app.web?.[0])}
        ${accessNote(info.access, t("Access to the host, allowed on install"))}
      </div>
      ${closeFooter(el)}`;
  },
});

// below the access to the host that variants need: which ones, and the user's consent
const trustSwitch = (dialog) => html`<div class="consent"><label class="toggle"><input type="checkbox" name="allowAccess" .checked=${dialog.allowAccess}
  @change=${(ev) => (dialog.allowAccess = ev.target.checked)}> ${t("I trust this app with this access")}</label></div>`;
const variantConsent = (dialog, variants) => html`<div class="text">${t("Only this variant needs it: {name}", { name: variants.filter(([, v]) => v.access?.length).map(([, v]) => v.name).join(", ") })}</div>${trustSwitch(dialog)}`;

// what the user switches for an app: update checks, the app launcher, its optional
// services and the variables of those turned on
dialog({
  id: "settings-dialog",
  heading: () => t("Settings"),
  properties: {
    services: () => [],
    chosen: () => ({ services: {}, variants: {} }), // once the user touches one
    options: () => ({}), // managed and launcher, when changed
    question: "", // asked before a needed service goes off
    allowAccess: false, // to the host, for a variant that needs more of it
    // the variables of the services that are off: asked when one is turned on
    fields: computed(({ services }) => {
      const fields = new Map();
      const off = services.flatMap((s) => {
        if (s.variants) return s.variants.filter((v) => !s.on || v.name !== s.variant);
        return s.optional && !s.on ? [{ ...s, service: s.name }] : [];
      });
      for (const { service, variables } of off) {
        for (const v of variables || []) {
          if (fields.has(v.key)) fields.get(v.key).services.push(service);
          else fields.set(v.key, { ...variableField(v, v.value ?? v.default), services: [service] });
        }
      }
      return [...fields.values()];
    }),
    changed: computed(({ services, chosen }) => Object.fromEntries(Object.entries(chosen.services).filter(([name, on]) => services.find((s) => s.name === name).on !== on))),
    // the variants that don't run yet: [service, variant]
    added: computed(({ services, chosen }) => runningVariants(services, chosen).filter(([s, v]) => !s.on || v.name !== s.variant)),
    access: computed(({ added }) => [...new Set(added.flatMap(([, v]) => v.access || []))].sort()),
    count: computed(({ changed, added, options }) => new Set([...Object.keys(changed), ...added.map(([s]) => s.name)]).size + Object.keys(options).length),
    dirty: computed(({ count, access, allowAccess }) => count > 0 && (!access.length || allowAccess)),
  },
  template: (el) => {
    const { app, services, question, added } = el;
    const switched = added.some(([s]) => s.on);
    const general = [
      { key: "managed", label: t("Check for updates"), hint: t("New versions show in Settings › Updates."), type: "boolean", value: Boolean(app.managed), hidden: !(app.compose && (app.editable || app.store)) },
      { key: "launcher", label: t("Show in app launcher"), hint: t("The app is on the launcher card."), type: "boolean", value: Boolean(app.launcher) },
    ];
    return html`
      <app-head .small=${true} .app=${app}></app-head>
      ${section("tune-variant", t("General"), html`<form-fields .fields=${general} @fields-changed=${(ev) => (el.options = ev.currentTarget.changed)}></form-fields>`)}
      ${services.length
        ? section(
            "layers-outline",
            t("Services · {n}", { n: services.length }),
            html`<service-settings id="services" .services=${services} .fields=${el.fields} @services-changed=${el.onChosen}></service-settings>`,
          )
        : nothing}
      <div class="notes">
        ${misfitNotes(services, el.chosen)}
        ${accessNote(el.access, t("Access to the host"), variantConsent(el, added))}
        ${switched
          ? html`<app-banner .icon=${"information-outline"} .heading=${t("When you save")}>
              <div class="text">${t("The other variant takes the place of the one that runs. It is undone when the new one doesn't come up.")}</div>
              <div class="text">${t("Folders and variables you added belong to one variant and don't move with the choice.")}</div></app-banner>`
          : nothing}
        ${services.some((s) => s.optional)
          ? html`<app-banner .icon=${"information-outline"} .heading=${t("Turning a service off")}>
              <div class="text">${t("Its container is removed. Its data stays for when you turn it on again.")}</div></app-banner>`
          : nothing}
      </div>
      ${question
        ? html`<app-banner class="question" .kind=${"error"} .icon=${"alert-circle-outline"}><div class="text">${question}</div>
            <button slot="actions" class="btn" @click=${() => (el.question = "")}>${t("No")}</button><button slot="actions" class="btn primary danger" @click=${el.apply}>${t("Yes")}</button></app-banner>`
        : nothing}
      ${saveFooter(el)}`;
  },
  methods: {
    // another choice: the question was about the one before
    onChosen(ev) {
      const before = String(this.access);
      this.chosen = ev.detail;
      this.question = "";
      if (String(this.access) !== before) this.allowAccess = false;
    },

    submit() {
      const { changed } = this;
      if (this.form("services")?.validate() === false) return;
      const needed = this.services.filter((s) => changed[s.name] === false && s.needed_by.length);
      if (!needed.length) {
        this.apply();
        return;
      }
      const reasons = needed.map((s) => t("{name} is needed by {apps}", { name: s.name, apps: s.needed_by.join(", ") }));
      this.question = `${reasons.join("; ")}. ${t("Turn it off anyway?")}`;
      this.scrollTo(".question");
    },

    apply() {
      this.question = "";
      const { app, panel, changed, added, access, options } = this;
      const values = filledIn(this.form("services")?.values() || {});
      this.save(async () => {
        if (Object.keys(changed).length || added.length) {
          await panel.call("set_services", {
            app: app.key,
            services: changed,
            ...(added.length ? { variants: Object.fromEntries(added.map(([s, v]) => [s.name, v.name])) } : {}),
            ...(Object.keys(values).length ? { values } : {}),
            ...(access.length ? { allow_host_access: true, allowed_access: access } : {}),
          });
        }
        const manage = Object.entries(options).map(([key, on]) => [key, on === "true"]);
        if (manage.length) await panel.call("manage", { app: app.key, ...Object.fromEntries(manage) });
      }, t("{name} saved", { name: app.name }));
    },
  },
});

// the environment of the services; changes go to compose.override.yaml
dialog({
  id: "environment-dialog",
  heading: () => t("Variables & Passwords"),
  properties: {
    info: {},
    // { id, service, key, value, now, secret, shown, custom, appValue, removed, reset },
    // and the added ones: { id, service, added, key, value }
    variables: () => [],
  },
  connected() {
    const { services, custom, changed } = this.info;
    this.variables = Object.entries(services).flatMap(([service, env]) =>
      Object.entries(env).map(([key, value]) => ({
        id: `${service} ${key}`,
        service,
        key,
        value: value ?? "",
        now: value ?? "",
        label: this.info.labels?.[key]?.label,
        secret: this.info.labels?.[key]?.secret || /pass|secret|token|key/i.test(key),
        custom: Boolean(custom?.[service]?.includes(key)),
        appValue: key in (changed?.[service] || {}) ? (changed[service][key] ?? "") : null,
      })),
    );
  },
  template: (el) => html`
    <app-head .small=${true} .app=${el.app}></app-head>
    ${Object.entries(el.info.services).map(([service, env]) => el.service(service, !Object.keys(env).length))}
    ${saveNote()}
    ${saveFooter(el)}`,
  methods: {
    service(service, empty) {
      const own = this.variables.filter((v) => v.service === service);
      return section("cube-outline", serviceText(this.app, service), html`
        ${own.filter((v) => !v.added && !v.removed).map((v) => this.variable(v))}
        ${empty ? html`<div class="muted">${t("No variables. Add one to change the app's settings.")}</div>` : nothing}
        ${own.filter((v) => v.added).map((v) => this.added(v))}
        <button class="btn add" @click=${() => this.add(service)}>${icon("plus")} ${t("Add variable")}</button>`);
    },

    variable(v) {
      const changed = v.appValue !== null && !v.reset;
      const link = (text, title, onClick) => html`<button type="button" class="link" title=${t(title)} @click=${onClick}>${t(text)}</button>`;
      return html`<labeled-field .label=${v.label} .code=${v.key} .chip=${(v.custom && t("added by you")) || (changed && t("your value")) || ""}>
        <input name=${v.key} aria-label=${v.label || v.key} type=${v.secret && !v.shown ? "password" : "text"} .value=${v.now} ?disabled=${v.reset}
          @input=${(ev) => this.edit(v, { now: ev.target.value })}>
        ${v.secret ? showButton(v.shown, () => this.edit(v, { shown: !v.shown })) : nothing}
        ${v.custom ? link("Remove", "Remove", () => this.edit(v, { removed: true })) : nothing}
        ${changed
          ? // shows the app's value; saving removes the user's value from the override
            link("Reset", "Reset to the app's value", () => this.edit(v, { now: v.appValue, reset: true }))
          : nothing}
        ${iconButton("content-copy", "Copy", () => this.panel.copy(v.now, this.renderRoot.querySelector("modal-dialog")), { small: true })}</labeled-field>`;
    },

    added(v) {
      return html`<div class="row added">
        <input class="mono key" placeholder=${t("NAME")} aria-label=${t("Name of the new variable")} .value=${v.key} @input=${(ev) => this.edit(v, { key: ev.target.value })}>
        <input class="mono grow" placeholder=${t("value")} aria-label=${t("Value of the new variable")} .value=${v.value} @input=${(ev) => this.edit(v, { value: ev.target.value })}>
        ${iconButton("delete-outline", "Remove", () => (this.variables = this.variables.filter((other) => other.id !== v.id)), { small: true })}</div>`;
    },

    edit(variable, change) {
      this.variables = this.variables.map((v) => (v.id === variable.id ? { ...v, ...change } : v));
    },

    async add(service) {
      this.variables = [...this.variables, { id: {}, service, added: true, key: "", value: "" }];
      const at = this.variables.filter((v) => v.added && Object.keys(this.info.services).indexOf(v.service) <= Object.keys(this.info.services).indexOf(service)).length - 1;
      await this.updateComplete;
      this.renderRoot.querySelectorAll(".added .key")[at].focus();
    },

    // service -> { variables, remove }: what Save sends
    get changes() {
      const services = {};
      const of = (v) => (services[v.service] ??= { variables: {}, remove: [] });
      for (const v of this.variables) {
        const key = v.key.trim();
        if (v.added) {
          if (key) of(v).variables[key] = v.value;
        } else if (v.removed || v.reset) of(v).remove.push(v.key);
        else if (v.now !== v.value) of(v).variables[v.key] = v.now;
      }
      return services;
    },

    get count() {
      return Object.values(this.changes).reduce((sum, { variables, remove }) => sum + Object.keys(variables).length + remove.length, 0);
    },

    submit() {
      const { app, panel, changes } = this;
      const wrong = this.variables.find((v) => v.added && v.key.trim() && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(v.key.trim()));
      if (wrong) {
        panel.toast(t("{name} is not a valid variable name: use letters, digits and _", { name: wrong.key.trim() }));
        return;
      }
      this.save(
        async () => {
          for (const [service, change] of Object.entries(changes)) await panel.call("set_environment", { app: app.key, service, ...change });
        },
        t("{name} variables saved", { name: app.name }),
      );
    },
  },
  style: `
    ${DIALOG}
    .row input.grow { width: auto; }
    .added { margin-top: ${SPACE.m}; }
    .added .key { flex: 0 0 40%; }
    .btn.add { margin-top: ${SPACE.m}; }
  `,
});

// the folders and volumes of the services; changes go to compose.override.yaml
dialog({
  id: "volumes-dialog",
  heading: () => t("Folders & volumes"),
  properties: {
    info: {},
    mounts: () => ({}), // service -> its folders and volumes
    service: "",
    source: "",
    target: "",
    readOnly: false,
    suggesting: false,
    unadded: "", // a folder filled in but not added, when Save was clicked
    // grouped suggestions for the folder field: [title, [{ source, note }]]
    known: computed(({ app, info }) => {
      const { home_assistant: ha, volumes, apps } = info.suggestions;
      return [
        ["Home Assistant", ha.map((m) => ({ source: m.source, note: `Home Assistant ${m.target}` }))],
        [t("Docker volumes"), volumes.map((v) => ({ source: v.source, note: v.app ? t("volume of {name}", { name: v.app }) : t("volume") }))],
        ...Object.entries(apps)
          .filter(([key]) => key !== app.key)
          .map(([key, mounts]) => [t("Used by {name}", { name: key }), mounts.map((m) => ({ source: m.source, note: t("as {path}", { path: m.target }) }))]),
      ];
    }),
    // those that match what is typed
    suggestions: computed(({ known, source, suggesting }) => {
      const query = source.toLowerCase();
      // a folder already chosen: the list goes, so the field below is in reach
      if (!suggesting || known.some(([, items]) => items.some((i) => i.source.toLowerCase() === query))) return [];
      return known
        .map(([title, items]) => [title, items.filter((i) => i.source.toLowerCase().includes(query) || i.note.toLowerCase().includes(query))])
        .filter(([, items]) => items.length);
    }),
  },
  connected() {
    this.mounts = this.info.services;
    [this.service] = Object.keys(this.mounts);
  },
  template: (el) => {
    const { app, info, mounts, service, unadded } = el;
    const names = Object.keys(mounts);
    const own = mounts[service];
    const config = info.suggestions.home_assistant.find((m) => m.target === "/config")?.source;
    const seesConfig = config && own.some((m) => m.source && (m.source === config || m.source.startsWith(`${config}/`)));
    return html`
      <app-head .small=${true} .app=${app}></app-head>
      ${names.length > 1
        ? section("cube-outline", t("Container"), html`<select id="service" aria-label=${t("Container")} .value=${service} @change=${(ev) => (el.service = ev.target.value)}>${names.map((name) => html`<option value=${name}>${serviceText(el.app, name)}</option>`)}</select>`)
        : nothing}
      ${section("folder-outline", t("Folders · {n}", { n: own.length }), own.length ? own.map((m) => el.mount(m)) : html`<div class="muted">${t("No folders or volumes.")}</div>`)}
      ${seesConfig
        ? banner("alert-outline", html`<div class="text">${rich("The app can read and change your Home Assistant configuration, including <code>secrets.yaml</code>.")}</div>`, "hold")
        : nothing}
      ${section("folder-plus-outline", t("Add a folder or volume"), el.addForm())}
      ${unadded
        ? html`<app-banner class="unadded" role="alert" .kind=${"hold"} .icon=${"alert-outline"}><div class="text">${rich("{folder} is filled in but not added. Click Add, or Save again to save without it.", { folder: html`<code>${unadded}</code>` })}</div></app-banner>`
        : nothing}
      ${saveNote()}
      ${saveFooter(el)}`;
  },
  methods: {
    mount(m) {
      const own = this.mounts[this.service];
      const remove = () => (this.mounts = { ...this.mounts, [this.service]: own.filter((other) => other !== m) });
      return html`<item-row .heading=${m.source || t("(anonymous volume)")} .detail=${html`${tag(m.target)} ${t(m.read_only ? "in the app, read-only" : "in the app")}`}>
        ${m.yours === false
          ? html`<app-chip title=${t("Comes with the app, so it stays")}>${t("from app")}</app-chip>`
          : html`<button type="button" class="link" @click=${remove}>${t("Remove")}</button>`}</item-row>`;
    },

    addForm() {
      const [source, target] = [t("Folder on the host or Docker volume"), t("Path in the app")];
      return html`<labeled-field .label=${source}><div><input id="source" aria-label=${source} placeholder="/mnt/media" autocomplete="off" .value=${this.source}
            @focus=${() => this.suggest(true)} @blur=${() => this.suggest(false)} @keydown=${this.onSourceKey}
            @input=${(ev) => {
              this.source = ev.target.value;
              this.suggest(true);
            }}>${this.suggestions.length
          ? // mousedown keeps the focus in the field while a suggestion is picked
            html`<div class="suggest" @mousedown=${(ev) => ev.preventDefault()}>${this.suggestions.map(
              ([title, items]) => html`<div class="group">${title}</div>${items.map(
                (i) => html`<button type="button" @click=${() => this.pick(i.source)}><span class="mono">${i.source}</span><span class="muted">${i.note}</span></button>`,
              )}`,
            )}</div>`
          : nothing}</div></labeled-field>
        <labeled-field .label=${target}><input id="target" aria-label=${target} placeholder="/media" .value=${this.target} @input=${(ev) => (this.target = ev.target.value)}></labeled-field>
        ${switchRow({ name: "read-only", label: t("Read-only"), detail: t("The app can read the folder, not change it."), on: this.readOnly }, (on) => (this.readOnly = on))}
        <button class="btn" @click=${this.addTyped}>${icon("plus")} ${t("Add")}</button>`;
    },

    async suggest(on) {
      this.suggesting = on;
      await this.updateComplete;
      this.renderRoot.querySelector(".suggest")?.scrollIntoView({ block: "nearest" });
    },

    pick(source) {
      this.source = source;
      this.target ||= this.defaultTarget(source);
      this.suggesting = false;
    },

    defaultTarget(source) {
      const name = source.replace(/\/+$/, "").split("/").pop() || "data";
      const base = this.info.workspaces[this.service] || "/mnt";
      return `${base.replace(/\/+$/, "")}/${name}`;
    },

    onSourceKey(ev) {
      if (ev.key === "Escape" && this.suggestions.length) {
        ev.preventDefault();
        ev.stopPropagation();
        this.suggesting = false;
      }
      // Enter: on to the path in the app, filled in from the folder
      if (ev.key === "Enter") {
        ev.preventDefault();
        const source = this.source.trim();
        if (source && !this.target.trim()) this.target = this.defaultTarget(source);
        this.renderRoot.getElementById("target").focus();
      }
    },

    addProblem(source, target) {
      if (!source) return t("Choose a folder or a volume.");
      if (!target.startsWith("/") || target === "/") return t("The path in the app must start with / and can't be / itself.");
      if (this.mounts[this.service].some((m) => m.target === target)) return t("{path} is already used in this app.", { path: target });
      return "";
    },

    // the folder in the fields joins the list
    addTyped() {
      const source = this.source.trim();
      const target = this.target.trim() || (source ? this.defaultTarget(source) : "");
      const problem = this.addProblem(source, target);
      if (problem) {
        this.panel.toast(problem);
        return;
      }
      const added = { source, target, read_only: this.readOnly, yours: true };
      this.mounts = { ...this.mounts, [this.service]: [...this.mounts[this.service], added] };
      this.source = "";
      this.target = "";
      this.readOnly = false;
      this.unadded = "";
    },

    // the services whose folders changed
    get changed() {
      const text = (mounts) => JSON.stringify(mounts.map((m) => [m.source, m.target, m.read_only]).sort());
      return Object.keys(this.mounts).filter((name) => text(this.mounts[name]) !== text(this.info.services[name]));
    },

    // a folder filled in but not added
    get typed() {
      return this.source.trim() || this.target.trim();
    },

    // the folders added and removed
    get count() {
      const text = (m) => JSON.stringify([m.source, m.target, m.read_only]);
      const added = (from, to) => to.filter((m) => !from.some((other) => text(other) === text(m))).length;
      return Object.entries(this.mounts).reduce((sum, [name, mounts]) => {
        const before = this.info.services[name];
        return sum + added(before, mounts) + added(mounts, before);
      }, 0);
    },

    // Save also warns about what is only typed
    get dirty() {
      return this.count > 0 || Boolean(this.typed);
    },

    submit() {
      const { app, panel, mounts, typed, changed } = this;
      // what is typed but not added is not saved: the first Save warns, the next
      // one saves without it
      if (typed && !this.unadded) {
        this.unadded = typed;
        this.scrollTo(".unadded");
        return;
      }
      this.unadded = "";
      if (!changed.length) {
        this.close();
        return;
      }
      this.save(
        async () => {
          for (const service of changed) {
            const volumes = mounts[service].map(({ source, target, read_only }) => ({ source, target, read_only }));
            await panel.call("set_volumes", { app: app.key, service, volumes });
          }
        },
        t("{name} folders saved", { name: app.name }),
      );
    },
  },
  style: `
    ${DIALOG}
    /* inline, not floating: the dialog body scrolls and would cut a floating list */
    .suggest { margin-top: ${SPACE.xs}; max-height: 240px; overflow: auto;
      background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 10px;
      box-shadow: 0 6px 24px rgba(0,0,0,.18); padding: ${SPACE.xs} 0; }
    .suggest .group { padding: ${SPACE.s} ${SPACE.m} ${SPACE.xs}; ${TEXT.label}
      color: var(--secondary-text-color); }
    .suggest button { display: block; width: 100%; text-align: left; border: none; background: none; padding: ${SPACE.xs} ${SPACE.m};
      font: inherit; color: inherit; cursor: pointer; }
    .suggest button:hover { background: var(--secondary-background-color); }
    .suggest button .muted { display: block; }
  `,
});

// installs an app of a store
dialog({
  id: "install-dialog",
  heading: () => t("Install"),
  properties: {
    roots: () => ({}), // { apps, data }: where files go
    first: true, // no port check since the dialog opened
    ports: {}, // the newest port check
    chosen: () => ({ services: {}, variants: {} }), // as "services-changed" gives it
    useExisting: false, // a data folder with files: only when ticked
    allowAccess: false,
    ignoreMissing: false, // install without what it requires
    requires: () => [], // the newest state of the requirements
    checking: true, // until "requirements-changed"
    name: "", // as the newest port check got it
    schedules: () => new Set(), // jobs to run on their schedule: only when ticked
  },
  connected() {
    const { app } = this;
    this.ports = app.ports;
    this.requires = app.requires;
    this.name = this.where()[0].value;
    const services = Object.fromEntries(app.services.filter((s) => s.optional).map((s) => [s.name, isOn(s)]));
    const variants = runningVariants(app.services, { services, variants: {} });
    this.chosen = { services, variants: Object.fromEntries(variants.map(([s, v]) => [s.name, v.name])) };
    this.checks = 0; // only the newest port check counts
  },
  // a port check still on its way is dropped
  disconnected() {
    clearTimeout(this.timer);
    this.checks += 1;
  },
  template: (el) => {
    const { app, roots, schedules } = el;
    const { notes, blocked } = el.notes();
    const jobs = app.jobs?.filter((j) => j.schedule) || [];
    const optionalNames = new Set(app.services.flatMap((s) => (s.variants ? s.variants.map((v) => v.service) : s.optional ? [s.name] : [])));
    // a variable of a service that is always on is a general one
    const fields = el.variables().map((f) => (f.services?.every((name) => optionalNames.has(name)) ? f : { ...f, services: null }));
    const general = fields.filter((f) => !f.services);
    const generated = app.variables.some((v) => v.type === "random");
    const access = el.access();
    return html`
      <app-head .app=${{ ...app, web: null, project: app.source, background: !app.web_port }}></app-head>
      ${section(
        "tune-variant",
        t("General"),
        html`<div><form-fields id="where" .fields=${el.where()} @fields-changed=${el.checkPorts}></form-fields>
          <div class="muted hint">${rich("Files go to {apps}, data to {data}.", { apps: tag(`${roots.apps}/<name>`), data: tag(`${roots.data}/<name>`) })}</div></div>`,
      )}
      ${app.services.length
        ? section(
            "layers-outline",
            t("Services · {n}", { n: app.services.length }),
            html`<service-settings id="services" .services=${app.services} .fields=${fields.filter((f) => f.services)} @services-changed=${(ev) => el.change({ chosen: ev.detail })}></service-settings>`,
          )
        : nothing}
      ${jobs.length
        ? section("clock-outline", t("Jobs"), html`${jobs.map(
              (j) => switchRow(
                { name: `schedule-${j.service}`, label: t("Run {job} on its schedule: {when}", { job: j.service, when: scheduleText(j.schedule) }), on: schedules.has(j.service) },
                () => (el.schedules = toggled(schedules, j.service)),
              ),
            )}
            <div class="muted hint">${t("Each makes an automation, where you change when it runs. Without it, run the job from its app card.")}</div>`)
        : nothing}
      ${app.entities.length ? section("shape-outline", t("Entities · {n}", { n: app.entities.length }), html`<div>${entityList(app.entities)}</div>`) : nothing}
      <div class="notes">
        <requirement-list .panel=${el.panel} .which=${{ app_id: app.store_id, name: el.name || undefined }} .requires=${app.requires} .mqtt=${app.mqtt}
          @requirements-changed=${el.onRequirements}>${el.installAnyway()}</requirement-list>
        ${portsNote(el.exposed(), el.ports.web_port)}
        ${misfitNotes(app.services, el.chosen)}
        ${accessNote(access, t("Access to the host"), trustSwitch(el))}
        ${notes.map(([style, text]) => banner(style === "bad" ? "alert-circle-outline" : "information-outline", html`<div class="text">${text}</div>`, style === "bad" ? "error" : ""))}
      </div>
      ${general.length || generated
        ? section(
            "key-outline",
            t("Variables & Passwords"),
            html`<form-fields id="variables" .fields=${general}></form-fields>
              ${generated ? html`<div class="muted hint">${t("Passwords and secrets are generated.")}</div>` : nothing}`,
          )
        : nothing}
      ${dialogFooter(el, t("Install"), el.install, { disabled: blocked, saving: "Installing…" })}`;
  },
  methods: {
    where() {
      const { app } = this;
      const name = (app.name_en || app.name)
        .normalize("NFKD")
        .replace(/[̀-ͯ]/g, "")
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, "-")
        .replace(/^-+|-+$/g, "");
      return [
        { key: "name", label: t("Name (compose project)"), value: name },
        { key: "APP_PORT", label: t("Web port"), type: "number", value: app.ports.web_port || app.web_port, hidden: !app.web_port },
      ];
    },

    variables() {
      const { ports } = this;
      // an earlier install's values replace the store defaults in fields not edited yet
      const earlier = (ports.reinstall && !ports.name_error && !ports.existing_data && ports.values) || {};
      return this.app.variables
        .filter((v) => v.type !== "random")
        .map((v) => ({
          ...variableField(v, v.type === "boolean" ? earlier[v.key]?.toLowerCase() : earlier[v.key]),
          services: v.services, // asked only while one of these is on
        }));
    },

    checkPorts() {
      clearTimeout(this.timer);
      this.timer = setTimeout(async () => {
        this.checks += 1;
        const check = this.checks;
        const { name, APP_PORT: port } = this.form("where").values();
        try {
          const ports = await this.panel.ws("store/ports", { app_id: this.app.store_id, web_port: Number(port) || undefined, name: name.trim() || undefined });
          if (check !== this.checks) return;
          this.setPorts(ports);
          if (!ports.name_error) this.name = name.trim();
        } catch (err) {
          this.panel.showError(err);
        }
      }, PORT_CHECK_MS);
    },

    // a different folder with files is asked again; another name moves the folders
    setPorts(ports) {
      if ((ports.existing_data || "") !== (this.ports.existing_data || "")) this.useExisting = false;
      this.change({ ports, first: false });
    },

    // a different list of access is asked again
    change(properties) {
      const before = String(this.access());
      Object.assign(this, properties);
      if (String(this.access()) !== before) this.allowAccess = false;
    },

    // the access to the host of the app with the chosen variants
    access() {
      const { access = [], variants_access: added = {} } = this.ports;
      const variants = runningVariants(this.app.services, this.chosen);
      return [...new Set([...access, ...variants.flatMap(([s, v]) => added[s.name]?.[v.name] || [])])].sort();
    },

    // other missing requirements (those of another name) are asked again
    onRequirements(ev) {
      const { requires, checking } = ev.detail;
      const names = (all) => unmet(all).map((r) => r.key).join();
      if (names(requires) !== names(this.requires)) this.ignoreMissing = false;
      Object.assign(this, { requires, checking });
    },

    // asked while something required is missing
    installAnyway() {
      if (!unmet(this.requires).length) return nothing;
      return html`<div class="consent"><label class="toggle"><input type="checkbox" name="ignoreMissing" .checked=${this.ignoreMissing} @change=${(ev) => (this.ignoreMissing = ev.target.checked)}> ${t("Install anyway. The app may not work until all is there.")}</label></div>`;
    },

    // the ports reachable on the network: the web port first, as it is filled in
    exposed() {
      const { app, ports } = this;
      const others = (ports.ports || []).filter((p) => p !== ports.web_port && p !== ports.requested_web_port && !ports.busy.includes(p));
      return [...(app.web_port && ports.web_port ? [ports.web_port] : []), ...others];
    },

    // what to know about the name, the ports and the data folder; `blocked` while the app can't be installed like this
    notes() {
      const { app, ports } = this;
      const asked = ports.requested_web_port;
      const notes = [];
      let blocked = false;
      const problem = (text) => {
        notes.push(["bad", text]);
        blocked = true;
      };
      // something the user has to agree to
      const consent = (name, text, label) => {
        const on = this[name];
        notes.push([on ? "info" : "bad", html`${text}
          <label class="toggle"><input type="checkbox" name=${name} .checked=${on} @change=${(ev) => (this[name] = ev.target.checked)}> ${label}</label>`]);
        blocked ||= !on;
      };

      if (ports.web_port_taken && ports.web_port === asked) problem(t("Port {port} is taken. Choose another one.", { port: asked }));
      else if (ports.web_port_taken && this.first) notes.push(["info", t("Port {port} is taken, so the free port {free} is filled in.", { port: asked, free: ports.web_port })]);
      else if (ports.web_port_taken) {
        const use = () => this.form("where").set("APP_PORT", String(ports.web_port));
        problem(html`${t("Port {port} is taken.", { port: asked })} <button class="chip-action" @click=${use}><app-chip .kind=${"info"}>${t("Use {port}", { port: ports.web_port })}</app-chip></button>`);
      }
      if (ports.busy.length) {
        problem(t("Port {ports} is used by another app or service, and {name} needs it, so it can't be installed.", { ports: ports.busy.join(", "), name: app.name }));
      }
      if (ports.name_error) {
        problem(ports.name_error.split("`").map((part, i) => (i % 2 ? html`<code>${part}</code>` : part)));
      } else if (ports.existing_data) {
        const text = "The data folder {folder} already has files. Use them for this app, for data moved from another host or CasaOS? The app gets new passwords, so a database in it may not open with them. Removing the app with its data later deletes this folder.";
        consent("useExisting", rich(text, { folder: html`<code>${ports.existing_data}</code>` }), t("Use the existing files"));
      } else if (ports.reinstall) {
        notes.push(["info", t("An earlier install of {name} is in this folder. It is installed again with its passwords and settings.", { name: app.name })]);
      }
      // access beyond its own folders and ports, and what is missing: the user decides
      blocked ||= this.access().length > 0 && !this.allowAccess;
      blocked ||= unmet(this.requires).length > 0 && !this.ignoreMissing;
      return { notes, blocked: blocked || this.checking };
    },

    async install() {
      const { app, panel, ports } = this;
      const services = this.form("services");
      const variables = this.form("variables");
      if (services?.validate() === false || variables?.validate() === false) return;
      const { name, ...port } = this.form("where").values();
      await this.save(
        () =>
          panel.call(
            "install",
            {
              store_app: app.store_id,
              name,
              values: filledIn({ ...port, ...variables?.values(), ...services?.values() }),
              services: this.chosen.services,
              ...(Object.keys(this.chosen.variants).length ? { variants: this.chosen.variants } : {}),
              use_existing_data: this.useExisting && Boolean(ports.existing_data),
              allow_host_access: this.allowAccess && this.access().length > 0,
              allowed_access: this.access(),
              schedules: [...this.schedules],
              ignore_requirements: this.ignoreMissing && Boolean(unmet(this.requires).length),
            },
            true,
          ),
        t("{name} installed", { name: app.name }),
      );
      if (this.result) panel.setTab("apps");
    },
  },
});

// live logs of a container
dialog({
  id: "logs-dialog",
  heading: ({ heading }) => t("Logs · {name}", { name: heading }),
  wide: true,
  properties: { heading: "", containers: () => [] },
  disconnected() {
    this.stop();
  },
  template: (el) => html`
    <div class="toolbar">
      ${el.containers.length > 1 ? html`<select id="container" @change=${(ev) => el.start(ev.target.value)}>${el.containers.map((c) => html`<option>${c}</option>`)}</select>` : nothing}
      <label class="toggle"><input type="checkbox" id="follow" checked> ${t("Follow")}</label></div>
    <pre></pre>
    <button slot="foot" class="btn" @click=${() => el.panel.copy(el.output.textContent, el.renderRoot.querySelector("modal-dialog"))}>${icon("content-copy")} ${t("Copy")}</button>
    ${closeFooter(el)}`,
  methods: {
    // the text is added as it comes: not a part of the template
    get output() {
      return this.renderRoot.querySelector("pre");
    },

    firstUpdated() {
      this.start(this.containers[0]);
    },

    async start(container) {
      this.stop();
      const { output, subscription } = this;
      output.textContent = "";
      let lines = 0;
      const show = (msg) => {
        if (msg.lines) {
          // the first batch is the tail: always show its end
          const atBottom = lines === 0 || output.scrollHeight - output.scrollTop - output.clientHeight < 40;
          // added to what is there: writing the whole text again is slow in a long log
          output.append(`${msg.lines.join("\n").replace(ANSI_CODES, "")}\n`);
          lines += msg.lines.length;
          if (lines > LOG_LINES_MAX) {
            output.textContent = output.textContent.split("\n").slice(-LOG_LINES_KEEP).join("\n");
            lines = LOG_LINES_KEEP;
          }
          if (atBottom && this.renderRoot.getElementById("follow").checked) output.scrollTop = output.scrollHeight;
        }
        if (msg.error) output.append(`\n[error] ${msg.error}\n`);
        if (msg.end) output.append("\n[container stopped]\n");
      };
      try {
        const unsubscribe = await this.panel.hass.connection.subscribeMessage((msg) => subscription === this.subscription && show(msg), {
          type: `${DOMAIN}/logs/subscribe`,
          container,
          tail: 300,
        });
        // another container was chosen, or the dialog closed, while subscribing
        if (subscription === this.subscription) this.unsubscribe = unsubscribe;
        else unsubscribe();
      } catch (err) {
        // for example a container removed meanwhile
        if (subscription === this.subscription) output.textContent = `[error] ${errorText(err)}\n`;
      }
    },

    // the newest subscription wins
    stop() {
      this.subscription = {};
      this.unsubscribe?.();
      this.unsubscribe = null;
    },
  },
  style: `
    ${DIALOG}
    ${TOOLBAR}
    pre { margin: 0; font-size: 12px; line-height: 1.45; white-space: pre-wrap; word-break: break-all;
      background: #121212; color: #ddd; padding: 12px; border-radius: 10px; min-height: 320px; max-height: 55vh; overflow: auto; }
  `,
});

// --- the panel ---

const appAction = (action) => (panel, { app }) => panel.ws("app/action", { app: app.key, action });

// a dialog that shows what the server knows about the app
const infoDialog = (id, question) => async (panel, { app }) => {
  const info = await panel.ws(question, { app: app.key });
  panel.openDialog(id, { app, info });
};

// What the buttons do, by name: (panel, { app, container, service, tag, store }).
// A dialog that saves by itself is not waited for, so its app stays usable.
const ACTIONS = {
  "check-updates": (panel) => panel.call("check_updates", { repositories: false }),
  "refresh-store": (panel) => panel.call("check_updates", { repositories: true }),

  async update(panel, { app }) {
    if (await panel.openDialog("update-dialog", { app })) await panel.callUpdate(app, "install");
  },

  async "allow-update"(panel, { app }) {
    const { latest, new_access: access } = app.update;
    const allowed = await panel.openDialog("question-dialog", {
      heading: t("Allow {name} more access?", { name: app.name }),
      text: html`${t("{version} asks for new access to the host:", { version: latest })}${list(access)}${t("Allow it and update?")}`,
      label: t("Allow and update"),
    });
    if (!allowed) return;
    await panel.call("manage", { app: app.key, allow_host_access: true, allowed_access: access });
    await panel.callUpdate(app, "install");
  },

  async skip(panel, { app }) {
    await panel.callUpdate(app, "skip");
    panel.toast(t("{name} {version} skipped", { name: app.name, version: app.update.latest }));
  },

  async "skip-service"(panel, { app, service, tag }) {
    await panel.call("skip_update", { app: app.key, services: [service] });
    panel.toast(t("{name} {version} skipped", { name: service, version: tag }));
  },

  async "update-service"(panel, { app, service, tag }) {
    const update = await panel.openDialog("question-dialog", {
      heading: t("Update {name}?", { name: service }),
      text: html`<div class="versions"><span class="mono">${service}</span> → <span class="to">${tag}</span></div>
        ${t("Only this service of {name} changes. If it's a database, back it up first.", { name: app.name })}`,
      label: t("Update"),
    });
    if (update) await panel.call("update_services", { app: app.key, services: [service], tag }, true);
  },

  async rollback(panel, { app }) {
    const version = await panel.openDialog("rollback-dialog", { app });
    if (version) await panel.callUpdate(app, "install", { version });
  },

  // what the app requires starts first, then its services in order
  start: appAction("start"),
  restart: appAction("restart"),

  async stop(panel, { app }) {
    const stop = await panel.openDialog("question-dialog", {
      heading: t("Stop {name}?", { name: app.name }),
      text: html`${t("All containers of the app stop.")}${requiredBy(app)}`,
      label: t("Stop"),
    });
    if (stop) await appAction("stop")(panel, { app });
  },

  async recreate(panel, { app }) {
    const recreate = await panel.openDialog("question-dialog", {
      heading: t("Recreate {name}?", { name: app.name }),
      text: t("All containers are created again from the compose files. Data in volumes stays."),
      label: t("Recreate"),
    });
    if (recreate) await panel.call("recreate", { app: app.key, pull: false });
  },

  async uninstall(panel, { app }) {
    const { apps_root: apps, data_root: data } = panel.state;
    const choice = await panel.openDialog("uninstall-dialog", { app, folders: [`${apps}/${app.key}`, `${data}/${app.key}`] });
    if (choice) await panel.call("uninstall", { app: app.key, ...choice });
  },

  logs(panel, { app }) {
    panel.openDialog("logs-dialog", { heading: app.name, containers: app.containers.map((c) => c.key) });
  },

  "container-logs"(panel, { container }) {
    panel.openDialog("logs-dialog", { heading: container, containers: [container] });
  },

  "container-restart": (panel, { container }) => panel.call("container_restart", { container }),

  about: infoDialog("about-dialog", "app/about"),

  environment: infoDialog("environment-dialog", "app/environment"),

  volumes: infoDialog("volumes-dialog", "app/volumes"),

  async settings(panel, { app }) {
    let services = [];
    try {
      if (app.configurable) services = await panel.ws("app/services", { app: app.key });
    } catch (err) {
      panel.showError(err); // the other switches still work
    }
    panel.openDialog("settings-dialog", { app, services });
  },

  async "update-rules"(panel, { app }) {
    const values = await panel.openDialog("update-rules-dialog", { app });
    if (values) await panel.call("manage", { app: app.key, managed: true, ...values });
  },

  track(panel, { app, service }) {
    const services = app.containers.filter((c) => c.service && (c.service === service ? !c.tracked : c.tracked)).map((c) => c.service);
    return panel.call("manage", { app: app.key, managed: true, services });
  },

  async "run-job"(panel, { app, service }) {
    const result = await panel.call("run_job", { app: app.key, service }, true);
    panel.toast(t("{job} done in {time}", { job: service, time: seconds(result?.duration) }));
  },

  async "schedule-job"(panel, { app, service }) {
    await panel.call("schedule_job", { app: app.key, service });
    panel.toast(t("{job} runs on a schedule now. Change it in its automation.", { job: service }));
  },

  async cleanup(panel) {
    const kinds = await panel.openDialog("cleanup-dialog", { disk: panel.state?.disk || {} });
    if (!kinds?.length) return;
    // one call for all: the server goes on when the page is closed or refreshed
    panel.pruning = true;
    let result;
    try {
      result = await panel.call("prune", { kind: kinds }, true);
    } finally {
      panel.pruning = false;
    }
    // what was removed before a failure stays removed: say so, and what failed
    const summary = t("Removed {n} items, freed {size}", { n: result?.removed ?? 0, size: bytes(result?.space_reclaimed ?? 0) });
    panel.toast(result?.error ? `${summary}. ${result.error}` : summary);
  },

  async install(panel, { store }) {
    const app = await panel.ws("store/app", { app_id: store });
    const { apps_root: apps, data_root: data } = panel.state;
    panel.openDialog("install-dialog", { app: { ...app, store_id: store }, roots: { apps, data } });
  },
};

const language = (hass) => (hass?.language || "en").split("-")[0];

component({
  id: "docker-apps-panel",
  properties: {
    hass: {},
    narrow: {},
    tab: tabFromHash,
    state: {},
    store: {},
    resources: {},
    error: "",
    pending: () => new Set(), // keys of actions this page runs (app, container, ...)
    pruning: false,
  },
  connected() {
    this.loads = 0; // the newest load wins; older answers are dropped
    this.dialogs = Promise.resolve(); // one dialog at a time, in the order asked for
    this.timer = setInterval(() => this.poll(), REFRESH_MS);
    // back on the page: a poll or retry stopped while away starts again
    if (this.hasUpdated) this.load();
  },
  disconnected() {
    clearInterval(this.timer);
    clearTimeout(this.retry);
    this.dropDialog?.();
  },
  template: (el) => {
    const { hass, narrow, tab, state } = el;
    if (!hass) return nothing;
    const host = state?.host;
    return html`
      <header><ha-menu-button .hass=${hass} .narrow=${narrow}></ha-menu-button><h1>${t("Apps")}</h1><span class="host">${host ? `${host.name} · Docker ${host.version} · ${host.arch}` : ""}</span></header>
      <nav role="tablist">${Object.entries(TABS).map(
        ([name, [, label]]) => html`<button role="tab" aria-selected=${String(name === tab)} class=${name === tab ? "active" : ""} @click=${() => el.setTab(name)}>${t(label)}</button>`,
      )}</nav>
      <main>${el.view()}</main>`;
  },
  methods: {
    // hass changes with every state in Home Assistant: only the menu button needs each
    // one; the panel renders on its own loads, and for another language
    shouldUpdate(changed) {
      if (changed.size > 1 || !changed.has("hass") || this.newLanguage(changed)) return true;
      this.renderRoot.querySelector("ha-menu-button").hass = this.hass;
      return false;
    },

    newLanguage(changed) {
      const before = changed.get("hass");
      return changed.has("hass") && (!before || language(this.hass) !== language(before));
    },

    willUpdate(changed) {
      if (!this.hass || !this.newLanguage(changed)) return;
      LANG = language(this.hass);
      this.load();
    },

    view() {
      const { tab, state, store, resources, pending, error } = this;
      if (error) return notice("alert-outline", error);
      // a tab opened before shows what it had while it loads again
      if (!state || (tab !== "apps" && !this[tab])) return html`<div class="empty">${t("Loading…")}</div>`;
      if (tab === "store") return html`<store-view .panel=${this} .state=${state} .store=${store} .pending=${pending}></store-view>`;
      if (tab === "resources") return html`<resources-view .panel=${this} .state=${state} .resources=${resources} .pruning=${this.pruning || Boolean(resources.pruning)}></resources-view>`;
      return html`<apps-view .panel=${this} .state=${state} .pending=${pending}></apps-view>`;
    },

    setTab(tab) {
      this.tab = tab;
      this.error = "";
      history.replaceState(history.state, "", `#${TABS[tab][0]}`);
      this.load();
    },

    // --- loading ---

    poll() {
      // the store refreshes only while an app is being installed
      const live = this.tab === "apps" || (this.tab === "store" && this.store?.apps.some((a) => a.installing));
      const menu = this.renderRoot.querySelector("apps-view")?.menu;
      // a slow load goes on: a new one would drop its answer, each time again
      if (this.hass && document.visibilityState === "visible" && live && !this.loading && !this.dropDialog && !menu) this.load();
    },

    async load() {
      const { tab } = this;
      this.loads += 1;
      const load = this.loads;
      this.loading = true;
      try {
        const [state, extra] = await Promise.all([tab !== "store" || !this.state ? this.ws("state") : this.state, tab === "apps" ? null : this.ws(tab)]);
        if (load !== this.loads) return;
        if (state.now) clockOffset = new Date(state.now).getTime() - Date.now();
        this.state = state;
        if (tab !== "apps") this[tab] = extra;
        // a clean-up from before a refresh: the lists again when it ends
        if (tab === "resources" && extra.pruning) this.loadLater(PRUNE_POLL_MS);
        this.error = "";
      } catch (err) {
        if (load !== this.loads) return;
        // while Home Assistant starts, the connection drops (a bare error code) or
        // Docker Apps isn't loaded yet: keep loading and try again
        // (a lost connection rejects with { error: { code: 3 } })
        if (typeof err === "number" || err.code === "unknown_command" || err.error?.code === 3) {
          this.loadLater(RETRY_MS);
          return;
        }
        this.error = errorText(err);
      } finally {
        if (load === this.loads) this.loading = false;
      }
    },

    // a load can end after the panel is gone: no timer then
    loadLater(ms) {
      clearTimeout(this.retry);
      if (this.isConnected) this.retry = setTimeout(() => this.load(), ms);
    },

    // --- Home Assistant ---

    ws(type, extra = {}) {
      // app and store names and texts come in the user's language where a store has it
      const texts = LOCALIZED.has(type) ? { language: this.hass.language || "en" } : {};
      return this.hass.connection.sendMessagePromise({ type: `${DOMAIN}/${type}`, ...texts, ...extra });
    },

    async call(service, data, response = false) {
      const result = await this.hass.callService(DOMAIN, service, data, undefined, false, response);
      return response ? result?.response : result;
    },

    // the app's update entity does it, as in Settings > Updates
    async callUpdate(app, service, extra = {}) {
      const entity = this.updateEntity(app);
      if (!entity) throw new Error(`update entity of ${app.name} not found`);
      await this.hass.callService("update", service, { entity_id: entity.entity_id, ...extra }, undefined, false);
    },

    // the app's update entity, by its translation key: entities the app declares
    // are on the same device
    updateEntity(app) {
      // indexed once per registry version: a render asks for each app, and
      // Home Assistant can have thousands of entities
      const { entities } = this.hass;
      if (this.indexed !== entities) {
        this.indexed = entities;
        const updates = Object.values(entities).filter((e) => e.device_id && e.translation_key === "update" && e.entity_id.startsWith("update."));
        this.updateEntities = new Map(updates.map((e) => [e.device_id, e]));
      }
      return this.updateEntities.get(app.device_id);
    },

    // an update that is not skipped (skipping is kept by the update entity)
    hasUpdate(app) {
      if (!app.update?.available) return false;
      const entity = this.updateEntity(app);
      const skipped = entity && this.hass.states[entity.entity_id]?.attributes.skipped_version;
      return !skipped || skipped !== app.update.latest;
    },

    toast(message) {
      emit(this, "hass-notification", { message });
    },

    showError(err) {
      this.toast(errorText(err));
    },

    async copy(text, root) {
      this.toast(t((await copyText(text, root)) ? "Copied" : "Copy failed"));
    },

    // --- actions and dialogs ---

    // one action per app (container, store app, ...) at a time; its buttons are
    // disabled until it ends, other apps stay usable
    async act(action, detail = {}) {
      const { app, container, service, store } = detail;
      const key = action === "run-job" ? jobKey(app, service) : app?.key || container || store || action;
      if (this.pending.has(key)) return;
      this.pending = toggled(this.pending, key);
      try {
        await ACTIONS[action](this, detail);
      } catch (err) {
        this.showError(err);
      } finally {
        this.pending = toggled(this.pending, key);
      }
      this.load();
    },

    // busy on the server (any browser), or an action of this page still runs; Home
    // Assistant's own app changes alone, as its update restarts Home Assistant
    isBusy(app) {
      const changing = (a) => Boolean(a.busy) || this.pending.has(a.key);
      if (changing(app)) return true;
      const isSelf = (a) => a.containers.some((c) => c.is_self);
      const others = this.state.apps.filter((a) => a !== app && changing(a));
      return isSelf(app) ? others.length > 0 : others.some(isSelf);
    },

    // a dialog asked for while another is open waits until that one closes
    openDialog(id, properties) {
      const closed = this.dialogs.then(() => this.showDialog(id, properties));
      this.dialogs = closed;
      return closed;
    },

    showDialog(id, properties) {
      if (!this.isConnected) return null;
      return new Promise((resolve) => {
        const dialog = Object.assign(document.createElement(id), { panel: this, ...properties });
        // also when the panel goes away while it is open
        this.dropDialog = () => {
          this.dropDialog = null;
          dialog.remove();
          resolve(dialog.result ?? null);
        };
        dialog.addEventListener("modal-closed", this.dropDialog);
        this.renderRoot.append(dialog);
      });
    },
  },
  style: `
    ${BASE}
    :host { background: var(--primary-background-color); color: var(--primary-text-color);
      min-height: 100vh; font-family: var(--ha-font-family-body, var(--paper-font-body1_-_font-family, sans-serif)); }
    header { display: flex; align-items: center; gap: 12px; padding: 0 16px; height: 56px;
      background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff); }
    header h1 { font-size: 20px; font-weight: 400; margin: 0; flex: 1; }
    header .host { font-size: 13px; opacity: .85; }
    nav { display: flex; gap: 4px; padding: 0 16px; border-bottom: 1px solid var(--divider-color);
      background: var(--card-background-color); overflow-x: auto; }
    nav button { background: none; border: none; padding: 14px 14px 12px; font: inherit; cursor: pointer; white-space: nowrap;
      color: var(--secondary-text-color); border-bottom: 2px solid transparent; }
    nav button.active { color: var(--primary-color); border-bottom-color: var(--primary-color); }
    main { padding: 16px; max-width: 1400px; margin: 0 auto; box-sizing: border-box; }
    @media (max-width: 600px) { main { padding: 12px; } header .host { display: none; } }
  `,
});
