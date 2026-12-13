// Docker Apps panel: apps, store, resources and live logs.
// Plain web component (no external libraries) so it works offline.
// cspell:words autorenew unsub

// Translations: the English text is the key and {name} fills in a value. The panel
// speaks Home Assistant's language where it has a translation, else English. The
// file is loaded with this file's version, so a new version isn't cached. Without
// it (not found, or blocked) the panel still works, in English.
const { TRANSLATIONS } = await import(new URL(`docker-apps-i18n.js${new URL(import.meta.url).search}`, import.meta.url)).catch(
  (err) => {
    console.warn("Docker Apps: no translations", err);
    return { TRANSLATIONS: {} };
  },
);
let LANG = "en";
// "Installed|app" is "Installed" in English: the part after | tells apart two
// uses of one English word that other languages say differently
const t = (text, vars = {}) =>
  ((TRANSLATIONS[LANG] || {})[text] ?? text.split("|")[0]).replace(/\{(\w+)\}/g, (match, key) => (Object.hasOwn(vars, key) ? vars[key] : match));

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

const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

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

// a selector that finds a button again after a re-render
const FOCUS_KEYS = ["action", "app", "container", "store", "service", "tab"];
const focusSelector = (el) => {
  const parts = FOCUS_KEYS.filter((k) => el.dataset[k] !== undefined).map(
    (k) => `[data-${k}="${CSS.escape(el.dataset[k])}"]`,
  );
  return parts.length ? parts.join("") : null;
};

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

const appStatus = (app) => {
  if (app.busy) return ["busy", busyLabel(app.busy)];
  const running = app.containers.filter((c) => c.state === "running");
  // a container that keeps failing is mostly between two starts
  if (app.containers.some((c) => c.state === "restarting")) return ["bad", "Restarting"];
  if (app.containers.some(failed)) return ["bad", running.length ? "Partly failed" : "Failed"];
  if (!running.length) return ["off", "Stopped"];
  if (running.some((c) => c.health === "unhealthy")) return ["bad", "Unhealthy"];
  if (running.some((c) => c.health === "starting")) return ["warn", "Starting"];
  if (running.length < app.containers.length) return ["warn", "Partly running"];
  return ["ok", "Running"];
};

const containerStatus = (c) => {
  if (failed(c)) return ["bad", `${t(c.state)} (${c.exit_code})`];
  if (c.state !== "running") return ["off", c.state];
  if (c.health === "unhealthy") return ["bad", "unhealthy"];
  if (c.health === "starting") return ["warn", "starting"];
  return ["ok", c.health || "running"];
};

const icon = (name) => `<ha-icon icon="mdi:${name}"></ha-icon>`;

// The app runs on the Docker host, reached at the same address as Home Assistant.
const webUrl = ([port, path, scheme]) => `${scheme || "http"}://${location.hostname}:${port}${path}`;

// Store descriptions and release notes are markdown; HA's own element renders them.
const markdown = (root, selector, text) => {
  const target = root.querySelector(selector);
  if (!target || !text) return;
  if (customElements.get("ha-markdown")) {
    const element = document.createElement("ha-markdown");
    element.breaks = true;
    element.content = text;
    target.replaceChildren(element);
  } else {
    target.textContent = text;
  }
};

// services of an app, with what the app says about them and their variables,
// ports and folders; optional ones get a switch (`on`: installed, else `enabled`),
// or read-only an on or off chip
const serviceList = (services, readOnly = false) =>
  `<ul class="list services">${services
    .map((s) => {
      const notes = [
        ["Variable", s.envs],
        ["Port", s.ports],
        ["Folder", s.volumes],
      ].flatMap(([kind, items]) =>
        (items || []).map((i) => `<li><span class="muted">${t(kind)}</span> <code>${esc(i.name)}</code>: ${esc(i.description)}</li>`),
      );
      const on = s.on ?? s.enabled;
      // the switch after the name: names line up, required ones have none
      const name = s.optional && readOnly
        ? `<b>${esc(s.name)}</b> <span class="chip ${on ? "ok" : "off"}">${t(on ? "On" : "Off")}</span>`
        : s.optional
        ? `<b>${esc(s.name)}</b> <label class="toggle" title="${t("On or off")}"><input type="checkbox" data-service="${esc(s.name)}" aria-label="${esc(s.name)}" ${on ? "checked" : ""}></label>`
        : `<b>${esc(s.name)}</b>`;
      const needed = s.needed_by?.length ? `<div class="muted">${esc(t("Needed by {apps}", { apps: s.needed_by.join(", ") }))}</div>` : "";
      return `<li>${name} <span class="muted mono">${esc(s.image)}</span>
        ${s.description ? `<div class="muted">${esc(s.description)}</div>` : ""}${needed}
        ${notes.length ? `<ul class="notes">${notes.join("")}</ul>` : ""}</li>`;
    })
    .join("")}</ul>`;

const ENTITY_ICONS = {
  sensor: "eye-outline",
  binary_sensor: "checkbox-marked-circle-outline",
  button: "gesture-tap-button",
  number: "ray-vertex",
  switch: "toggle-switch-outline",
};

// what an app needs and adds (x-docker-apps), shown the same way in the install
// and the about dialog; read-only in about
const appSections = (app, readOnly = false) => {
  // an app required with `required: false` is used only when it is installed
  const required = (app.requires || []).filter((r) => r.required !== false);
  const optional = (app.requires || []).filter((r) => r.required === false);
  const services = app.services || [];
  const optionalCount = services.filter((s) => s.optional).length;
  return `
    ${required.length ? `<div class="banner ${required.every((r) => r.installed) ? "" : "error"}">${icon("link-variant")}<div class="grow">${esc(t("Requires {apps}. It is started before this app.", { apps: required.map((r) => `${r.app}${r.installed ? "" : ` (${t("not installed: install it first")})`}`).join(", ") }))}</div></div>` : ""}
    ${optional.length ? `<div class="banner">${icon("link-variant")}<div class="grow">${esc(t("Uses {apps} when installed: started before this app.", { apps: optional.map((r) => r.app).join(", ") }))}</div></div>` : ""}
    ${app.mqtt ? `<div class="banner ${app.mqtt.available ? "" : "error"}">${icon("access-point-network")}<div class="grow">${t(app.mqtt.available ? "Connected to the broker of the MQTT integration: its entities appear in Home Assistant by themselves." : "This app adds its entities over MQTT. Set up the MQTT integration first, or set the broker in the app later.")}</div></div>` : ""}
    ${services.length ? fold(esc(t(optionalCount ? "Containers · {n}, {optional} optional" : "Containers · {n}", { n: services.length, optional: optionalCount })), serviceList(services, readOnly)) : ""}
    ${app.entities?.length ? fold(esc(t("Entities · {n}", { n: app.entities.length })), `<ul class="list">${app.entities.map((e) => `<li>${icon(ENTITY_ICONS[e.platform] || "shape-outline")} ${esc(e.name || e.key)} <span class="muted">${esc(t(e.platform.replace("_", " ")))}</span></li>`).join("")}</ul><div class="muted hint">${t("Added to Home Assistant on the app's device.")}</div>`) : ""}`;
};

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

// an app without a web UI runs in the background: a service (a broker, a database)
// (known only for store apps: another app may serve its UI on the host network)
const backgroundChip = () =>
  `<span class="chip off" title="${esc(t("No web UI: it runs in the background"))}">${icon("cog-outline")}${t("Background")}</span>`;

// a warning for apps other apps require
const requiredBy = (app) =>
  app.required_by?.length ? `<div class="banner error">${icon("alert-outline")}<div class="grow">${esc(t("Required by {apps}: they may stop working.", { apps: app.required_by.join(", ") }))}</div></div>` : "";

// a section that starts folded; its title says what is in it
const fold = (title, body) =>
  `<details class="fold"><summary>${icon("chevron-right")}${title}</summary>${body}</details>`;

// the switches of serviceList: {service: on}
const chosenServices = (root) =>
  Object.fromEntries([...root.querySelectorAll("[data-service]")].map((i) => [i.dataset.service, i.checked]));

// `title` is translated here (an already translated one stays as it is)
const iconButton = (action, name, title, { data = "", disabled = false, small = false } = {}) =>
  `<button class="icon-btn ${small ? "small" : ""}" title="${esc(t(title))}" aria-label="${esc(t(title))}" data-action="${action}" ${data} ${disabled ? "disabled" : ""}>${icon(name)}</button>`;

const tile = (value, label, accent = false) =>
  `<div class="tile ${accent ? "accent" : ""}"><div class="value">${value}</div><div class="label">${esc(t(label))}</div></div>`;

const reclaimable = (disk) => (disk?.images_reclaimable || 0) + (disk?.volumes_reclaimable || 0);

// dialog footer: Cancel and one action button; `data-r` names the action
const footer = (label, r = "yes", style = "primary", disabled = false) =>
  `<button class="btn" data-r="no">${t("Cancel")}</button><button class="btn ${style}" data-r="${r}" ${disabled ? "disabled" : ""}>${label}</button>`;

const STYLE = `
  :host { display: block; background: var(--primary-background-color); color: var(--primary-text-color);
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

  .tiles { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); margin-bottom: 16px; }
  .tile { background: var(--card-background-color); border: 1px solid var(--divider-color);
    border-radius: var(--ha-card-border-radius, 12px); padding: 12px 14px; }
  .tile .value { font-size: 22px; font-weight: 500; }
  .tile .label { font-size: 12px; color: var(--secondary-text-color); text-transform: uppercase; letter-spacing: .04em; }
  .tile.accent .value { color: var(--primary-color); }

  .toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 16px; }
  input, select { padding: 8px 10px; border-radius: 8px; font: inherit; box-sizing: border-box;
    border: 1px solid var(--divider-color); background: var(--card-background-color); color: inherit; }
  .toolbar input:not([type="checkbox"]) { flex: 1; min-width: 160px; }

  .grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); align-items: start; }
  .card { background: var(--card-background-color); border-radius: var(--ha-card-border-radius, 12px);
    box-shadow: var(--ha-card-box-shadow, none); border: 1px solid var(--divider-color); box-sizing: border-box; min-width: 0; }
  .card > .section { padding: 14px 16px; }
  .card > .section + .section { border-top: 1px solid var(--divider-color); }

  .row { display: flex; align-items: center; gap: 12px; min-width: 0; }
  .grow { flex: 1; min-width: 0; }
  .name { font-weight: 500; font-size: 16px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .name .chip { margin-left: 6px; vertical-align: middle; font-weight: 400; }
  .muted { color: var(--secondary-text-color); font-size: 13px; }
  .ellipsis { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .app-icon { width: 44px; height: 44px; border-radius: 10px; object-fit: contain; flex: none;
    background: var(--secondary-background-color); display: grid; place-items: center; color: var(--secondary-text-color); }

  .chip { font-size: 12px; padding: 3px 10px; border-radius: 12px; white-space: nowrap; display: inline-flex; align-items: center; gap: 4px; }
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
  button.chip { border: none; cursor: pointer; font: inherit; font-size: 12px; }
  .dot { width: 8px; height: 8px; border-radius: 50%; flex: none; background: var(--secondary-text-color); }
  .dot.ok { background: var(--success-color, #43a047); }
  .dot.warn { background: var(--warning-color, #ef8a00); }
  .dot.bad { background: var(--error-color, #db4437); }

  .metrics { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
  .metric { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; padding: 4px 10px;
    border-radius: 8px; background: var(--secondary-background-color); }
  .metric ha-icon { --mdc-icon-size: 16px; color: var(--secondary-text-color); }

  .banner { display: flex; align-items: center; gap: 12px; margin-top: 12px; padding: 10px 12px; border-radius: 10px;
    background: rgba(var(--rgb-primary-color, 3,169,244), .10); }
  .banner ha-icon { color: var(--primary-color); }
  .banner.hold { background: rgba(var(--rgb-warning-color, 255,152,0), .12); }
  .banner.hold ha-icon { color: var(--warning-color, #ef8a00); }
  .banner.error { background: rgba(var(--rgb-error-color, 219,68,55), .10); }
  .banner .title { font-weight: 500; font-size: 14px; }
  .text { font-size: 14px; line-height: 1.5; }
  .hint { margin-top: 12px; }
  ul.list { margin: 0; padding-left: 20px; line-height: 1.8; font-size: 14px; }
  ul.list.services label.toggle { display: inline-flex; margin: 0; vertical-align: middle; }
  ul.list ul.notes { margin: 0 0 4px; padding-left: 16px; line-height: 1.5; font-size: 13px; overflow-wrap: anywhere; }

  button.btn { font: inherit; font-size: 14px; padding: 7px 14px; border-radius: 8px; cursor: pointer; white-space: nowrap;
    border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); }
  button.btn.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: var(--primary-color); }
  button.btn.danger { color: var(--error-color, #db4437); }
  button.btn.primary.danger { background: var(--error-color, #db4437); border-color: var(--error-color, #db4437);
    color: #fff; }
  button:disabled { opacity: .45; cursor: default; }
  .icon-btn { width: 36px; height: 36px; border-radius: 50%; border: none; background: transparent; cursor: pointer;
    color: var(--secondary-text-color); display: inline-grid; place-items: center; flex: none; }
  .icon-btn:hover:not(:disabled) { background: var(--secondary-background-color); color: var(--primary-text-color); }
  .icon-btn.small { width: 32px; height: 32px; }
  .icon-btn.small ha-icon { --mdc-icon-size: 18px; }
  /* an action with its name next to the icon; the name hides on narrow screens */
  .act { display: inline-flex; align-items: center; gap: 6px; height: 36px; padding: 0 10px; border-radius: 18px; border: none;
    background: transparent; color: var(--secondary-text-color); font: inherit; font-size: 14px; cursor: pointer; white-space: nowrap; }
  .act:hover:not(:disabled) { background: var(--secondary-background-color); color: var(--primary-text-color); }
  .act ha-icon { --mdc-icon-size: 20px; }
  .reason { margin-top: 4px; font-size: 12px; overflow-wrap: anywhere;
    color: color-mix(in srgb, var(--error-color, #db4437) 70%, var(--primary-text-color)); }
  .entities-link { display: inline-flex; align-items: center; gap: 6px; margin-top: 8px; font-size: 13px; text-decoration: none; }
  .entities-link ha-icon { --mdc-icon-size: 16px; }

  .containers-toggle { display: flex; align-items: center; gap: 6px; width: 100%; padding: 0; border: none;
    background: none; font: inherit; font-size: 13px; color: var(--secondary-text-color); cursor: pointer; }
  .containers-toggle ha-icon { --mdc-icon-size: 18px; transition: transform .15s; }
  .containers-toggle.open ha-icon { transform: rotate(90deg); }
  .container { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 4px 10px; align-items: center;
    padding: 10px 0; border-top: 1px solid var(--divider-color); }
  .container:first-of-type { margin-top: 8px; }
  .container .info { min-width: 0; }
  .container .line { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; font-size: 12px; color: var(--secondary-text-color); }
  .container .tools { display: flex; align-items: center; gap: 2px; }

  .footer { display: flex; align-items: center; gap: 4px; padding: 6px 8px 6px 16px; }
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
  .filter-chip { display: inline-flex; align-items: center; gap: 6px; height: 36px; padding: 0 12px; border-radius: 18px; cursor: pointer;
    font: inherit; font-size: 14px; border: 1px solid var(--divider-color); background: transparent; color: var(--primary-text-color); }
  .filter-chip ha-icon { --mdc-icon-size: 18px; color: var(--secondary-text-color); }
  .filter-chip.on { background: rgba(var(--rgb-primary-color, 3,169,244), .12); border-color: var(--primary-color);
    color: color-mix(in srgb, var(--primary-color) 60%, var(--primary-text-color)); }
  .filter-chip.on ha-icon { color: inherit; }
  .filter-chip .count { font-size: 12px; color: var(--secondary-text-color); }
  /* store cards of a row have the same height */
  .grid.store { align-items: stretch; }
  .menu-wrap { position: relative; }
  .menu { position: absolute; right: 0; bottom: 40px; z-index: 5; min-width: 200px; padding: 6px 0;
    background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 10px;
    box-shadow: 0 6px 24px rgba(0,0,0,.18); }
  .menu button { display: flex; align-items: center; gap: 12px; width: 100%; padding: 10px 16px; border: none; background: none;
    font: inherit; font-size: 14px; color: inherit; cursor: pointer; text-align: left; white-space: nowrap; }
  .menu button:hover:not(:disabled) { background: var(--secondary-background-color); }
  .menu button ha-icon { --mdc-icon-size: 20px; color: var(--secondary-text-color); }
  .menu button.danger, .menu button.danger ha-icon { color: var(--error-color, #db4437); }
  progress { width: 100%; height: 4px; margin-top: 12px; accent-color: var(--primary-color); }

  .card + .card { margin-top: 16px; }
  /* in a grid the gap spaces the cards: a margin would start them lower than their row */
  .grid > .card + .card { margin-top: 0; }
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  th, td { text-align: left; padding: 8px; border-bottom: 1px solid var(--divider-color); vertical-align: middle; }
  th { color: var(--secondary-text-color); font-weight: 500; font-size: 12px; text-transform: uppercase; letter-spacing: .04em; }
  .scroll { overflow-x: auto; }
  code, .mono { font-family: var(--ha-font-family-code, monospace); font-size: 13px; }
  .app-id { font-size: 11px; padding: 1px 6px; border-radius: 4px; background: var(--secondary-background-color); color: var(--secondary-text-color); }

  dialog { border: none; border-radius: 16px; padding: 0; width: min(640px, calc(100vw - 32px));
    background: var(--card-background-color); color: var(--primary-text-color); box-shadow: 0 12px 48px rgba(0,0,0,.3); }
  dialog.wide { width: min(1000px, calc(100vw - 32px)); }
  dialog::backdrop { background: rgba(0,0,0,.5); }
  dialog .head { display: flex; align-items: center; gap: 12px; padding: 18px 20px 8px; }
  dialog .head .name { font-size: 20px; }
  dialog .body { padding: 8px 20px 16px; max-height: 70vh; overflow: auto; overscroll-behavior: contain; }
  dialog .body li { overflow-wrap: anywhere; }
  .mount { display: grid; grid-template-columns: auto minmax(0, 1fr) auto auto; gap: 4px 10px; align-items: center;
    padding: 10px 0; border-top: 1px solid var(--divider-color); }
  .mount ha-icon { color: var(--secondary-text-color); }
  .mount .paths { min-width: 0; font-size: 13px; }
  .mount .paths .mono { overflow-wrap: anywhere; }
  .mount label.check { display: inline-flex; align-items: center; gap: 6px; margin: 0; font-size: 13px; color: inherit; white-space: nowrap; }
  .mount label.check input, .add label.check input { width: auto; }
  .mount label.check:has(input:disabled) { color: var(--secondary-text-color); }
  .add { display: grid; gap: 8px; margin-top: 4px; }
  .add label.check { display: inline-flex; align-items: center; gap: 6px; margin: 4px 0 0; color: inherit; }
  .combo { position: relative; }
  /* inline, not floating: the dialog body scrolls and would cut a floating list */
  .suggest { margin-top: 4px; max-height: 240px; overflow: auto;
    background: var(--card-background-color); border: 1px solid var(--divider-color); border-radius: 10px;
    box-shadow: 0 6px 24px rgba(0,0,0,.18); padding: 4px 0; }
  .suggest .group { padding: 8px 12px 4px; font-size: 11px; font-weight: 500; text-transform: uppercase; letter-spacing: .04em;
    color: var(--secondary-text-color); }
  .suggest button { display: block; width: 100%; text-align: left; border: none; background: none; padding: 6px 12px;
    font: inherit; color: inherit; cursor: pointer; }
  .suggest button:hover { background: var(--secondary-background-color); }
  .suggest button .muted { display: block; font-size: 12px; }
  dialog .foot { display: flex; gap: 8px; justify-content: flex-end; padding: 12px 20px 18px; }
  dialog label { display: block; margin: 14px 0 6px; font-size: 13px; color: var(--secondary-text-color); }
  dialog input, dialog select { width: 100%; }
  dialog input:disabled, dialog select:disabled { opacity: .6; }
  dialog input.invalid { border-color: var(--error-color, #db4437); }
  dialog label.toggle { display: flex; color: inherit; font-size: 14px; margin: 16px 0 0; }
  dialog h3, details.fold > summary { font-size: 13px; font-weight: 500; color: var(--secondary-text-color);
    text-transform: uppercase; letter-spacing: .04em; margin: 18px 0 6px; }
  details.fold > summary { display: flex; align-items: center; gap: 4px; cursor: pointer; list-style: none; margin: 0; }
  details.fold > summary::-webkit-details-marker { display: none; }
  details.fold > summary ha-icon { --mdc-icon-size: 18px; transition: transform .15s; }
  details.fold[open] > summary ha-icon { transform: rotate(90deg); }
  details.fold { margin: 18px 0 6px; }
  details.fold > :not(summary) { margin-top: 6px; }
  .versions { display: flex; align-items: center; gap: 10px; font-size: 18px; margin: 4px 0 8px; flex-wrap: wrap; }
  .versions .mono { font-size: 18px; }
  .versions .from { color: var(--secondary-text-color); }
  .versions .to { color: var(--primary-color); font-weight: 500; }
  .md { font-size: 14px; line-height: 1.5; white-space: pre-wrap; max-height: 240px; overflow: auto;
    padding: 10px 12px; border-radius: 10px; background: var(--secondary-background-color); }
  .md ha-markdown { white-space: normal; }
  pre.logs { margin: 0; font-size: 12px; line-height: 1.45; white-space: pre-wrap; word-break: break-all;
    background: #121212; color: #ddd; padding: 12px; border-radius: 10px; min-height: 320px; max-height: 55vh; overflow: auto; }
  .notice { display: flex; gap: 10px; align-items: flex-start; padding: 12px 14px; border-radius: 10px; margin-bottom: 12px; font-size: 14px;
    background: rgba(var(--rgb-warning-color, 255,152,0), .12); }
  .about { display: flex; flex-direction: column; gap: 16px; }
  .about-head { display: flex; gap: 16px; align-items: center; }
  .app-icon.big { width: 72px; height: 72px; border-radius: 16px; }
  .app-icon.big ha-icon { --mdc-icon-size: 40px; }
  .about-title { font-size: 22px; font-weight: 500; line-height: 1.25; overflow-wrap: anywhere; }
  .about .tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .facts { display: grid; grid-template-columns: max-content 1fr; gap: 6px 16px; margin: 0; font-size: 14px;
    padding: 12px 14px; border-radius: 10px; background: var(--secondary-background-color); }
  .facts dt { color: var(--secondary-text-color); }
  .facts dd { margin: 0; overflow-wrap: anywhere; }
  .links { display: flex; flex-wrap: wrap; gap: 8px; }
  .links:empty { display: none; }
  .link-chip { display: inline-flex; align-items: center; gap: 6px; padding: 6px 12px; border-radius: 18px; font-size: 14px;
    text-decoration: none; border: 1px solid var(--divider-color); color: var(--primary-color); }
  .link-chip:hover { background: var(--secondary-background-color); }
  .link-chip ha-icon { --mdc-icon-size: 18px; }
  .notice.tips { margin: 0; background: rgba(var(--rgb-info-color, 3,169,244), .12); }
  .notice.tips .md { background: none; padding: 0; max-height: none; }
  .md.about-text { max-height: 40vh; background: none; padding: 0; }
  .empty { padding: 48px 16px; text-align: center; color: var(--secondary-text-color); }
  .empty.small { padding: 16px; }
  .grid > .empty { grid-column: 1 / -1; }
  a { color: var(--primary-color); }
  .menu hr { border: none; border-top: 1px solid var(--divider-color); margin: 6px 0; }
  .cleanup .text { flex: 1; }
  .cleanup .size { color: var(--secondary-text-color); font-size: 13px; padding-left: 12px; }
  @media (max-width: 600px) {
    main { padding: 12px; } .grid { grid-template-columns: 1fr; } header .host { display: none; }
    /* one compact row of numbers, then the apps */
    .tiles { grid-template-columns: repeat(auto-fit, minmax(70px, 1fr)); gap: 6px; margin-bottom: 12px; }
    .tile { padding: 6px 8px; } .tile .value { font-size: 17px; } .tile .label { font-size: 10px; }
    /* touch targets of 44 px (40 px for row tools) */
    .icon-btn { width: 44px; height: 44px; } .icon-btn.small { width: 40px; height: 40px; }
    .act { height: 44px; padding: 0 12px; } .act .label { display: none; }
    .container .line, .reason { font-size: 13px; }
    .filter-chip { height: 44px; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { transition: none !important; }
  }
`;

// an error's text: an Error, Home Assistant's { code, message }, or a
// connection's { error: { code, message } }
const errorText = (err) => err?.message || err?.error?.message || (typeof err === "object" ? JSON.stringify(err) : String(err));

class DockerAppsPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._tab = tabFromHash();
    this._filter = "";
    this._category = "";
    this._repo = "";
    this._installedOnly = false;
    this._state = null;
    this._store = null;
    this._resources = null;
    this._expandedApps = new Set();
    this._menu = null;
    this._error = null;
    this._shown = STORE_PAGE;
    this._loadSeq = 0; // the newest _load wins; older answers are dropped
    this._pending = new Set(); // keys of actions this page runs (app, container, ...)
    this._logGen = 0; // the newest log subscription wins
    this._dialogQueue = []; // dialogs waiting for the open one to close
    // Home Assistant can set these before this module has loaded: they are then
    // plain properties that hide the setters below
    for (const prop of ["narrow", "hass"]) {
      if (Object.hasOwn(this, prop)) {
        const value = this[prop];
        delete this[prop];
        this[prop] = value;
      }
    }
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    LANG = (hass.language || "en").split("-")[0];
    if (first) {
      this._renderShell();
      this._load();
    } else {
      this.shadowRoot.querySelector("ha-menu-button").hass = hass;
    }
  }

  set narrow(value) {
    this._narrow = value;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.narrow = value;
  }

  connectedCallback() {
    this._timer = setInterval(() => {
      // the store refreshes only while an app is being installed
      const live = this._tab === "apps" || (this._tab === "store" && this._store?.apps.some((a) => a.installing));
      if (document.visibilityState === "visible" && live && !this._dialogOpen() && !this._menu) this._load();
    }, REFRESH_MS);
    // on the document: a re-render moves the focus out of the panel
    this._onKey = (ev) => {
      if (!this._menu) return;
      if (ev.key === "Escape") {
        const app = this._menu;
        this._closeMenu();
        this.shadowRoot.querySelector(`[data-action=menu][data-app="${CSS.escape(app)}"]`)?.focus();
      } else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        const items = [...this.shadowRoot.querySelectorAll(".menu [role=menuitem]")];
        const at = items.indexOf(this.shadowRoot.activeElement);
        const down = ev.key === "ArrowDown";
        // from outside the menu: its first or last item
        const next = at < 0 ? (down ? 0 : items.length - 1) : at + (down ? 1 : -1);
        items[(next + items.length) % items.length]?.focus();
        ev.preventDefault();
      }
    };
    document.addEventListener("keydown", this._onKey);
    // back on the page: a poll or retry stopped while away starts again
    if (this._resume && this._hass) this._load();
  }

  disconnectedCallback() {
    this._resume = true;
    clearInterval(this._timer);
    clearTimeout(this._retry);
    document.removeEventListener("keydown", this._onKey);
    this._stopLogs();
  }

  _dialogOpen() {
    return this.shadowRoot.querySelector("dialog[open]") !== null;
  }

  async _ws(type, extra = {}) {
    // app and store names and texts come in the user's language where a store has it
    const language = LOCALIZED.has(type) ? { language: this._hass.language || "en" } : {};
    return this._hass.connection.sendMessagePromise({ type: `${DOMAIN}/${type}`, ...language, ...extra });
  }

  async _call(service, data, response = false) {
    try {
      const result = await this._hass.callService(DOMAIN, service, data, undefined, false, response);
      return response ? result?.response : result;
    } catch (err) {
      this._toast(errorText(err));
      err.notified = true;
      throw err;
    }
  }

  _toast(message) {
    this.dispatchEvent(new CustomEvent("hass-notification", { detail: { message }, bubbles: true, composed: true }));
  }

  _showError(err) {
    if (!err.notified) this._toast(errorText(err));
  }

  async _load() {
    const tab = this._tab;
    const seq = ++this._loadSeq;
    const extraView = { store: "store", resources: "resources" }[tab];
    try {
      const needState = tab !== "store" || !this._state;
      const [state, extra] = await Promise.all([
        needState ? this._ws("state") : this._state,
        extraView ? this._ws(extraView) : null,
      ]);
      if (seq !== this._loadSeq) return;
      this._state = state;
      if (state.now) clockOffset = new Date(state.now).getTime() - Date.now();
      if (tab === "store") this._store = extra;
      if (tab === "resources") {
        this._resources = extra;
        // a clean-up from before a refresh: the lists again when it ends
        if (extra.pruning) this._loadLater(() => this._tab === "resources" && this._load(), PRUNE_POLL_MS);
      }
      this._error = null;
    } catch (err) {
      if (seq !== this._loadSeq) return;
      // while Home Assistant starts, the connection drops (a bare error code) or
      // Docker Apps isn't loaded yet: keep loading and try again
      // (a lost connection rejects with { error: { code: 3 } })
      if (typeof err === "number" || err.code === "unknown_command" || err.error?.code === 3) {
        this._loadLater(() => this._load(), RETRY_MS);
        return;
      }
      this._error = errorText(err);
    }
    this._renderMain();
  }

  // a load can end after the panel is gone: no timer then
  _loadLater(load, ms) {
    clearTimeout(this._retry);
    if (this.isConnected) this._retry = setTimeout(load, ms);
  }

  _renderShell() {
    this.shadowRoot.innerHTML = `
      <style>${STYLE}</style>
      <header><ha-menu-button></ha-menu-button><h1>${t("Apps")}</h1><span class="host"></span></header>
      <nav role="tablist">${Object.entries(TABS)
        .map(([tab, [, label]]) => `<button role="tab" data-tab="${tab}" aria-selected="${tab === this._tab}" class="${tab === this._tab ? "active" : ""}">${esc(t(label))}</button>`)
        .join("")}</nav>
      <main><div class="empty">${t("Loading…")}</div></main>
      <dialog id="dialog"></dialog>`;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    menu.hass = this._hass;
    menu.narrow = this._narrow;
    this.shadowRoot.querySelector("nav").addEventListener("click", (ev) => {
      const tab = ev.target.dataset?.tab;
      if (tab) this._setTab(tab);
    });
    const main = this.shadowRoot.querySelector("main");
    main.addEventListener("click", (ev) => this._onClick(ev));
    main.addEventListener("input", (ev) => this._onInput(ev));
    main.addEventListener("change", (ev) => this._onChange(ev));
    // the app menu closes on a click anywhere else (and on Escape, see connectedCallback)
    this.shadowRoot.addEventListener("click", (ev) => {
      if (this._menu && !ev.target.closest(".menu, [data-action=menu]")) this._closeMenu();
    });
  }

  _closeMenu() {
    this._menu = null;
    this._renderMain();
  }

  _setTab(tab) {
    this._tab = tab;
    history.replaceState(history.state, "", `#${TABS[tab][0]}`);
    this._filter = "";
    this._menu = null;
    this.shadowRoot.querySelectorAll("nav button").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
      b.setAttribute("aria-selected", b.dataset.tab === tab);
    });
    this.shadowRoot.querySelector("main").innerHTML = `<div class="empty">${t("Loading…")}</div>`;
    this._load();
  }

  _renderMain() {
    const main = this.shadowRoot.querySelector("main");
    const host = this._state?.host;
    this.shadowRoot.querySelector(".host").textContent = host ? `${host.name} · Docker ${host.version} · ${host.arch}` : "";
    if (this._error) {
      main.innerHTML = `<div class="notice">${icon("alert-outline")}<div>${esc(this._error)}</div></div>`;
      return;
    }
    // the focus moves to the same control after the re-render: by its id, else by
    // what it does and to what (a card's Restart, a container's Logs, ...)
    const focused = main.contains(this.shadowRoot.activeElement) ? this.shadowRoot.activeElement : null;
    const focusAt = focused && (focused.id ? `#${CSS.escape(focused.id)}` : focusSelector(focused));
    const caret = focused?.selectionStart;
    const render = { apps: () => this._renderApps(), store: () => this._renderStore(), resources: () => this._renderResources() };
    main.innerHTML = render[this._tab]();
    if (focusAt) {
      const el = main.querySelector(focusAt);
      el?.focus();
      if (typeof caret === "number" && el?.setSelectionRange) el.setSelectionRange(caret, caret);
    }
  }

  // --- installed apps ---

  _renderApps() {
    const state = this._state;
    if (!state) return `<div class="empty">${t("Loading…")}</div>`;
    const notices = [];
    if (state.read_only) notices.push(t("Read-only mode: actions are turned off in the integration options."));
    if (state.mounted && state.apps.some((a) => a.compose) && !state.apps.some((a) => a.editable)) {
      notices.push(t("The apps folder isn't mounted into Home Assistant, so updates are off. Mount {folder} at the same path.", { folder: `<code>${esc(state.apps_root)}</code>` }));
    }
    const filter = this._filter.toLowerCase();
    const apps = state.apps.filter((a) => !filter || a.name.toLowerCase().includes(filter));
    const updates = state.apps.filter((a) => this._hasUpdate(a)).length;
    return `
      ${notices.map((n) => `<div class="notice">${icon("information-outline")}<div>${n}</div></div>`).join("")}
      <div class="tiles">
        ${tile(state.apps.length, "Apps")}
        ${tile(`${state.host.running}<span class="muted"> / ${state.host.containers}</span>`, "Running")}
        ${tile(updates, "Updates", updates > 0)}
        ${tile(bytes(reclaimable(state.disk)), "Reclaimable")}
      </div>
      <div class="toolbar">
        <input id="filter" placeholder="${t("Search apps")}" value="${esc(this._filter)}" data-input="filter">
        <button class="btn" data-action="check-updates" ${this._pending.has("check-updates") ? "disabled" : ""}>${icon("refresh")} ${t("Check for updates")}</button>
      </div>
      <div class="grid">${apps.map((a) => this._renderApp(a, state.read_only)).join("") || `<div class="empty">${t("No apps")}</div>`}</div>`;
  }

  _renderApp(app, readOnly) {
    const [cls, label] = appStatus(app);
    const cpu = app.containers.reduce((s, c) => s + (c.cpu || 0), 0);
    const mem = app.containers.reduce((s, c) => s + (c.memory || 0), 0);
    const started = app.containers.map((c) => c.started).filter(Boolean).sort()[0];
    const finished = app.containers.map((c) => c.finished).filter(Boolean).sort().at(-1);
    const update = app.update;
    const k = esc(app.key);
    const data = `data-app="${k}"`;
    const isSelf = app.containers.some((c) => c.is_self);
    const version = update?.installed || app.version || "";
    let iconName = "docker";
    if (app.compose) iconName = "layers-outline";
    if (isSelf) iconName = "home-assistant";
    const appIcon = app.icon ? `<img class="app-icon" src="${esc(app.icon)}" alt="">` : `<div class="app-icon">${icon(iconName)}</div>`;
    const busy = this._isBusy(app);

    let banner = "";
    if (update?.blocked) {
      const allow = update.new_access?.length && !readOnly;
      banner = `<div class="banner hold">${icon("pause-circle-outline")}<div class="grow"><div class="title">${t("Update on hold")}</div>
        <div class="muted">${esc(update.blocked)}</div></div>
        ${allow ? `<button class="btn primary" data-action="allow-update" ${data} ${busy ? "disabled" : ""}>${t("Allow and update")}</button>` : ""}</div>`;
    } else if (!app.busy && this._hasUpdate(app)) {
      // while the app changes, a check can see it half updated: no banner then
      const latest = update.latest?.startsWith(`${update.installed} (+`) ? t("newer images") : update.latest;
      // the same app version in a new package (revision): what changes is below
      const samePackage = update.latest?.startsWith(`${update.installed} (package `);
      const title = samePackage
        ? t("Package update: {version}", { version: update.installed })
        : t("Update available: {version}", { version: latest });
      const changes = update.changes.length;
      const what = update.store && !changes
        ? update.error ? t("Update check failed: {error}", { error: update.error }) : t("No new images, only the app's settings change")
        : t(changes === 1 ? "1 service changes" : "{n} services change", { n: changes });
      banner = `<div class="banner">${icon("arrow-up-circle-outline")}<div class="grow">
          <div class="title">${esc(title)}</div>
          <div class="muted">${esc(what)}</div></div>
        ${readOnly ? "" : `<button class="btn" data-action="skip" ${data} ${busy ? "disabled" : ""} title="${t("Hide this version until a newer one comes")}">${t("Skip")}</button>
          <button class="btn primary" data-action="update" ${data} ${busy ? "disabled" : ""}>${t("Update")}</button>`}</div>`;
    } else if (update?.error) {
      banner = `<div class="banner error">${icon("alert-circle-outline")}<div class="grow muted">${esc(t("Update check failed: {error}", { error: update.error }))}</div></div>`;
    }
    // why a container stopped with an error, and where to read more
    const broken = app.containers.find(failed);
    const failure = broken
      ? `<div class="banner error">${icon("alert-circle-outline")}<div class="grow"><div class="title">${esc(t("{name} stopped with exit code {code}", { name: broken.service || broken.name, code: broken.exit_code }))}</div>
          ${broken.reason ? `<div class="reason mono">${esc(broken.reason)}</div>` : ""}</div>
          <button class="btn" data-action="container-logs" data-container="${esc(broken.key)}">${t("Logs")}</button></div>`
      : "";

    // grouped: about · configure · maintenance · danger
    const canManage = !readOnly && app.compose && (app.editable || app.store);
    const menuItems = [
      app.store ? ["about", "information-outline", "About…"] : null,
      "-",
      app.configurable ? ["environment", "cog-outline", "Settings & passwords…"] : null,
      app.configurable ? ["volumes", "folder-multiple-outline", "Folders & volumes…"] : null,
      app.configurable ? ["optional-services", "toggle-switch-outline", "Services…"] : null,
      canManage ? ["managed", app.managed ? "checkbox-marked-outline" : "checkbox-blank-outline", "Check for updates"] : null,
      app.managed && !app.store ? ["settings", "tune-variant", "Update settings…"] : null,
      ["launcher", app.launcher ? "checkbox-marked-outline" : "checkbox-blank-outline", "Show in app launcher"],
      "-",
      app.compose && app.editable ? ["recreate", "autorenew", "Recreate"] : null,
      app.history?.length && app.editable ? ["rollback", "history", "Roll back…"] : null,
      "-",
      isSelf ? null : ["uninstall", "delete-outline", "Remove…", "danger"],
    ]
      .filter(Boolean)
      // no divider at the ends or twice in a row
      .filter((item, i, all) => item !== "-" || (i > 0 && i < all.length - 1 && all[i + 1] !== "-"));
    // the main actions with their names (hidden on narrow screens)
    const act = (action, name, text) =>
      `<button class="act" data-action="${action}" ${data} ${busy ? "disabled" : ""} title="${esc(t(text))}" aria-label="${esc(t(text))}">${icon(name)}<span class="label">${esc(t(text))}</span></button>`;
    // a container in a restart loop counts as running: Stop ends the loop
    const up = (c) => c.state === "running" || c.state === "restarting";
    const power = cls === "off" || (cls === "bad" && !app.containers.some(up))
      ? act("start", "play", "Start")
      : act("stop", "stop", "Stop");
    const actions = `
      <div class="section footer">
        ${app.web ? `<a class="icon-btn" href="${esc(webUrl(app.web))}" target="_blank" rel="noopener" title="${t("Open web UI")}" aria-label="${t("Open web UI")}">${icon("open-in-new")}</a>` : ""}
        ${iconButton("logs", "text-box-outline", t("Logs"), { data })}
        <span class="grow"></span>
        ${readOnly ? "" : act("restart", "restart", "Restart")}
        ${readOnly || isSelf ? "" : power}
        ${readOnly || !menuItems.length ? "" : `<div class="menu-wrap">
          ${iconButton("menu", "dots-vertical", t("More"), { data: `${data} aria-haspopup="menu" aria-expanded="${this._menu === app.key}"`, disabled: busy })}
          ${this._menu === app.key ? `<div class="menu" role="menu">${menuItems
            .map((item) => (item === "-"
              ? "<hr>"
              : `<button role="menuitem" class="${item[3] || ""}" data-action="${item[0]}" ${data}>${icon(item[1])}${esc(t(item[2]))}</button>`))
            .join("")}</div>` : ""}
        </div>`}
      </div>`;

    const open = this._expandedApps.has(app.key);
    return `
      <div class="card">
        <div class="section">
          <div class="row">
            ${appIcon}
            <div class="grow">
              <div class="name">${esc(app.name)}${app.store && !app.web ? ` ${backgroundChip()}` : ""}</div>
              <div class="muted ellipsis">${esc(version)}${this._state.apps.some((a) => a !== app && a.name === app.name) ? ` · <span class="mono" title="${t("Folder")}">${esc(app.key)}</span>` : ""}${app.source || app.source_removed ? ` · <span title="${t("Installed from")}">${esc(app.source || t("a removed repository"))}</span>` : ""}</div>
            </div>
            <span class="chip ${cls}">${icon(STATUS_ICONS[cls] || "circle-outline")}${esc(t(label))}</span>
          </div>
          ${app.busy ? `<progress ${app.progress == null ? "" : `value="${app.progress}" max="100"`}></progress>` : ""}
          ${banner}${failure}
          ${started
            ? `<div class="metrics">
                <span class="metric" title="CPU">${icon("cpu-64-bit")}${cpu.toFixed(1)}%</span>
                <span class="metric" title="${t("Memory")}">${icon("memory")}${bytes(mem)}</span>
                <span class="metric" title="${t("Up since")}">${icon("clock-outline")}${since(started)}</span>
              </div>`
            : finished ? `<div class="metrics"><span class="metric">${icon("clock-outline")}${esc(t("stopped {time} ago", { time: since(finished) }))}</span></div>` : ""}
        </div>
        <div class="section">
          <button class="containers-toggle ${open ? "open" : ""}" data-action="toggle" ${data} aria-expanded="${open}">
            ${icon("chevron-right")} ${esc(t(app.containers.length === 1 ? "1 container" : "{n} containers", { n: app.containers.length }))}
          </button>
          ${open ? app.containers.map((c) => this._renderContainer(app, c, readOnly, busy)).join("") : ""}
          ${app.entities && app.entity_devices?.length
            ? `<a class="entities-link" href="/config/entities?device=${app.entity_devices.map(encodeURIComponent).join(",")}" title="${esc(t("Entities of the app and of the devices connected via it (MQTT)"))}">${icon("shape-outline")}${esc(t(app.entities === 1 ? "1 entity" : "{n} entities", { n: app.entities }))}</a>`
            : ""}
        </div>
        ${actions}
      </div>`;
  }

  _renderContainer(app, c, readOnly, busy) {
    const [cls, label] = containerStatus(c);
    const canTrack = app.managed && !readOnly && !app.store && c.service;
    const track = canTrack
      ? `<button class="chip ${c.tracked ? "info" : "off"}" data-action="track" data-app="${esc(app.key)}" data-service="${esc(c.service)}"
           title="${t(c.tracked ? "Updated with the app. Click to stop tracking." : "Not updated with the app. Click to track.")}">
           ${icon(c.tracked ? "check" : "minus")}${t(c.tracked ? "Tracked" : "Not tracked")}</button>`
      : "";
    const newer = c.latest
      ? `<span class="chip ${c.required ? "warn" : "info"}">${icon("arrow-up")}${esc(c.latest)}${c.required ? ` ${t("required")}` : ""}</span>`
      : "";
    // a store app: the user's image instead of the store's, and a newer one upstream
    const held = c.held
      ? `<span class="chip warn" title="${esc(t("Your compose.override.yaml sets this image. The store's version is {version}.", { version: c.held }))}">${icon("pin-outline")}${esc(t("Your version · store has {version}", { version: c.held }))}</span>`
      : "";
    const upstream = c.upstream
      ? `<span class="chip off" title="${esc(t("A newer image exists, but the app's store hasn't adopted it yet. It comes with a store update."))}">${icon("information-outline")}${esc(t("{version} upstream", { version: c.upstream }))}</span>`
      : "";
    const serviceData = `data-app="${esc(app.key)}" data-service="${esc(c.service)}" data-tag="${esc(c.latest)}"`;
    const vars = { version: c.latest, service: c.service };
    // a store app changes as one package: its services are not updated alone
    const updateOne = c.latest && !c.tracked && !readOnly && app.editable && !app.store
      ? iconButton("skip-service", "skip-next-outline", t("Skip {version} of {service}", vars), { data: serviceData, disabled: busy, small: true }) +
        iconButton("update-service", "arrow-up-bold-circle-outline", t("Update {service} to {version}", vars), { data: serviceData, disabled: busy, small: true })
      : "";
    const containerData = `data-container="${esc(c.key)}"`;
    return `
      <div class="container">
        <span class="dot ${cls}" role="img" title="${esc(t(label))}" aria-label="${esc(t(label))}"></span>
        <div class="info">
          <div class="ellipsis"><b>${esc(c.service || c.name)}</b> <span class="muted mono">${esc(c.image)}</span></div>
          <div class="line">
            <span>${esc(t(label))}</span>
            ${c.state === "running"
              ? `<span>${c.cpu == null ? "–" : `${c.cpu.toFixed(1)}%`} CPU</span>
                 <span>${bytes(c.memory)}</span>
                 <span>${esc(t("up {time}", { time: since(c.started) }))}</span>`
              : c.finished ? `<span>${esc(t("stopped {time} ago", { time: since(c.finished) }))}</span>` : ""}
            ${c.restarts ? `<span>${esc(t("{n} restarts", { n: c.restarts }))}</span>` : ""}
            ${track}${newer}${held}${upstream}
          </div>
          ${failed(c) && c.reason ? `<div class="reason mono">${esc(c.reason)}</div>` : ""}
        </div>
        <div class="tools">
          ${updateOne}
          ${iconButton("container-logs", "text-box-outline", "Logs", { data: containerData, small: true })}
          ${readOnly || c.is_self ? "" : iconButton("container-restart", "restart", "Restart", { data: containerData, disabled: busy, small: true })}
        </div>
      </div>`;
  }

  // --- store ---

  _renderStore() {
    const store = this._store;
    if (!store) return `<div class="empty">${t("Loading…")}</div>`;
    if (!store.repositories.length) {
      return `<div class="empty">${icon("store-outline")}<p>${t("No app store repositories yet.")}</p>
        <p>${t("Add one in {link} › <b>Add app store</b>.", { link: `<a href="/config/integrations/integration/${DOMAIN}">${t("Settings › Devices &amp; services › Docker Apps")}</a>` })}</p></div>`;
    }
    const filter = this._filter.toLowerCase();
    // a removed repository counts as "all"
    const repo = store.repositories.some((r) => r.id === this._repo) ? this._repo : "";
    const inRepo = store.apps.filter((a) => !repo || a.repo_id === repo);
    // stores spell categories differently ("media", "Media"): one entry, capitalized
    const labels = new Map();
    for (const c of inRepo.flatMap((a) => a.categories)) {
      const key = c.toLowerCase();
      if (!labels.has(key) || labels.get(key) === key) labels.set(key, c);
    }
    const categories = [...labels].sort(([a], [b]) => a.localeCompare(b));
    // a category the chosen repository doesn't have counts as "all"
    const category = labels.has(this._category) ? this._category : "";
    const apps = inRepo.filter(
      (a) =>
        (!filter || a.name.toLowerCase().includes(filter) || (a.tagline || "").toLowerCase().includes(filter)) &&
        (!category || a.categories.some((c) => c.toLowerCase() === category)) &&
        (!this._installedOnly || a.installed),
    );
    const installed = inRepo.filter((a) => a.installed).length;
    return `
      ${store.repositories.filter((r) => r.error).map((r) => `<div class="notice">${icon("alert-outline")}<div>${esc(r.name)}: ${esc(r.error)}</div></div>`).join("")}
      <div class="toolbar">
        <input id="filter" placeholder="${esc(t("Search {n} apps", { n: inRepo.length }))}" value="${esc(this._filter)}" data-input="filter">
        ${store.repositories.length > 1
          ? `<select data-input="repo" id="repo"><option value="">${t("All repositories")}</option>
              ${store.repositories.map((r) => `<option value="${esc(r.id)}" ${r.id === repo ? "selected" : ""}>${esc(r.name)}</option>`).join("")}</select>`
          : ""}
        <select data-input="category" id="category"><option value="">${t("All categories")}</option>
          ${categories.map(([key, label]) => `<option value="${esc(key)}" ${key === category ? "selected" : ""}>${esc(label[0].toUpperCase() + label.slice(1))}</option>`).join("")}</select>
        <button class="filter-chip ${this._installedOnly ? "on" : ""}" data-action="installed-only" aria-pressed="${!!this._installedOnly}">
          ${icon(this._installedOnly ? "check" : "filter-variant")}${t("Installed")} <span class="count">${installed}</span></button>
        <button class="btn" data-action="refresh-store" ${this._pending.has("refresh-store") ? "disabled" : ""}>${icon("refresh")} ${t("Refresh")}</button>
      </div>
      <div class="grid store">${apps.slice(0, this._shown).map((a) => this._renderStoreApp(a)).join("") || `<div class="empty">${t("No apps found")}</div>`}</div>
      ${apps.length > this._shown ? `<div class="empty"><button class="btn" data-action="more">${esc(t("Show more ({n} left)", { n: apps.length - this._shown }))}</button></div>` : ""}`;
  }

  _renderStoreApp(app) {
    const repo = this._store.repositories.find((r) => r.id === app.repo_id);
    const appIcon = app.icon ? `<img class="app-icon" loading="lazy" src="${esc(app.icon)}" alt="">` : `<div class="app-icon">${icon("package-variant")}</div>`;
    let action = `<button class="btn primary" data-action="install" data-store="${esc(app.id)}">${t("Install")}</button>`;
    if (app.installed) action = `<span class="chip ok" title="${esc(app.installed)}">${icon("check")}${t("Installed|app")}</span>`;
    else if (app.installing) action = `<span class="chip busy">${icon("progress-download")}${t("Installing…")}</span>`;
    else if (!app.supported) action = `<span class="chip off">${esc(t("Not for {arch}", { arch: this._state?.host?.arch || t("this CPU") }))}</span>`;
    else if (this._state?.read_only) action = "";
    return `
      <div class="card"><div class="section">
        <div class="row">${appIcon}
          <div class="grow"><div class="name">${esc(app.name)}${app.background ? ` ${backgroundChip()}` : ""}</div>
          <div class="muted ellipsis">${esc(app.version)} · ${esc(repo?.name || "")}</div>
          <div class="ellipsis"><code class="app-id" title="${t("App ID")}">${esc(app.app_id)}</code></div></div>
          ${action}
        </div>
        <div class="muted hint">${esc(app.tagline)}</div>
      </div></div>`;
  }

  // --- resources ---

  _renderResources() {
    const res = this._resources;
    const disk = this._state?.disk;
    if (!res) return `<div class="empty">${t("Loading…")}</div>`;
    const readOnly = this._state?.read_only;
    // a clean-up started from this page, or still running from before a refresh
    const pruning = this._pruning || res.pruning;
    const table = (title, headers, rows) => `
      <div class="card"><div class="section"><div class="name">${t(title)}</div></div>
        <div class="scroll"><table><tr>${headers.map((h) => `<th>${t(h)}</th>`).join("")}</tr>${rows}</table></div></div>`;
    return `
      <div class="tiles">
        ${tile(bytes(disk?.images_size), t("Images · {n} unused", { n: disk?.images_unused ?? "–" }))}
        ${tile(bytes(disk?.volumes_size), t("Volumes · {n} unused", { n: disk?.volumes_unused ?? "–" }))}
        ${tile(bytes(disk?.build_cache_size), "Build cache")}
        ${tile(bytes(reclaimable(disk)), "Reclaimable", true)}
      </div>
      ${readOnly ? "" : `<div class="toolbar">
        <button class="btn" data-action="cleanup" ${pruning ? "disabled" : ""}>${icon("broom")} ${pruning ? t("Removing…") : t("Clean up…")}</button>
      </div>`}
      ${table(
        "Images",
        ["Tag", "Size", "Created", "Used"],
        res.images
          .sort((a, b) => b.size - a.size)
          .map((i) => `<tr><td class="mono">${esc(i.tags.join(", ") || i.id.slice(7, 19))}</td><td>${bytes(i.size)}</td>
            <td>${i.created ? new Date(i.created * 1000).toLocaleDateString() : "–"}</td>
            <td>${i.in_use ? `<span class="chip ok">${t("in use")}</span>` : `<span class="chip off">${t("unused")}</span>`}</td></tr>`)
          .join(""),
      )}
      ${table("Volumes", ["Name", "App", "Driver"], res.volumes.map((v) => `<tr><td class="mono">${esc(v.name)}</td><td>${esc(v.project || "–")}</td><td>${esc(v.driver)}</td></tr>`).join(""))}
      ${table("Networks", ["Name", "App", "Driver"], res.networks.map((n) => `<tr><td class="mono">${esc(n.name)}</td><td>${esc(n.project || "–")}</td><td>${esc(n.driver)}</td></tr>`).join(""))}`;
  }

  // --- events ---

  _onInput(ev) {
    if (ev.target.dataset.input !== "filter") return;
    this._filter = ev.target.value;
    this._shown = STORE_PAGE;
    this._renderMain();
  }

  _onChange(ev) {
    const { input } = ev.target.dataset;
    if (input === "category" || input === "repo") {
      this[`_${input}`] = ev.target.value;
      this._shown = STORE_PAGE;
      this._renderMain();
    }
  }

  async _onClick(ev) {
    const button = ev.target.closest("[data-action]");
    if (!button || button.disabled) return;
    const { action, app, container, store, service, tag } = button.dataset;
    const appInfo = this._state?.apps.find((a) => a.key === app);
    if (action === "toggle") {
      if (!this._expandedApps.delete(app)) this._expandedApps.add(app);
      this._renderMain();
      return;
    }
    if (action === "installed-only") {
      this._installedOnly = !this._installedOnly;
      this._shown = STORE_PAGE;
      this._renderMain();
      return;
    }
    if (action === "more") {
      this._shown += STORE_PAGE;
      this._renderMain();
      return;
    }
    if (action === "menu") {
      this._menu = this._menu === app ? null : app;
      this._renderMain();
      // keyboard users land in the menu; arrows move, Escape closes
      this.shadowRoot.querySelector(".menu [role=menuitem]")?.focus();
      return;
    }
    if (this._menu) this._closeMenu();
    // one action per app (container, store app, ...) at a time; its buttons are
    // disabled until it ends, other apps stay usable
    const key = app || container || store || action;
    if (this._pending.has(key)) return;
    this._pending.add(key);
    this._renderMain();
    try {
      switch (action) {
        case "check-updates":
          await this._call("check_updates", { repositories: false });
          break;
        case "refresh-store":
          await this._call("check_updates", { repositories: true });
          break;
        case "update":
          if (await this._confirmUpdate(appInfo)) await this._callEntity("update", "install", appInfo);
          break;
        case "allow-update": {
          const list = appInfo.update.new_access.map((a) => `<li>${esc(a)}</li>`).join("");
          if (!(await this._confirm(t("Allow {name} more access?", { name: appInfo.name }), `${esc(t("{version} asks for new access to the host:", { version: appInfo.update.latest }))}<ul class="list">${list}</ul>${t("Allow it and update?")}`, t("Allow and update")))) break;
          await this._call("manage", { app, allow_host_access: true, allowed_access: appInfo.update.new_access });
          await this._callEntity("update", "install", appInfo);
          break;
        }
        case "skip":
          await this._callEntity("update", "skip", appInfo);
          this._toast(t("{name} {version} skipped", { name: appInfo.name, version: appInfo.update.latest }));
          break;
        case "skip-service":
          await this._call("skip_update", { app, services: [service] });
          this._toast(t("{name} {version} skipped", { name: service, version: tag }));
          break;
        case "rollback": {
          const version = await this._pick(t("Roll back {name}", { name: appInfo.name }), t("Bring back the compose files of an earlier version. Its data is not rolled back: if the newer version already changed it (for example a database upgrade), the earlier version may not start."), appInfo.history);
          if (version) await this._callEntity("update", "install", appInfo, { version });
          break;
        }
        // what the app requires starts first, then its services in order
        case "restart":
        case "start":
          await this._ws("app/action", { app, action });
          break;
        case "stop":
          if (!(await this._confirm(t("Stop {name}?", { name: appInfo.name }), `${t("All containers of the app stop.")}${requiredBy(appInfo)}`, t("Stop")))) break;
          await this._ws("app/action", { app, action });
          break;
        case "recreate":
          if (await this._confirm(t("Recreate {name}?", { name: appInfo.name }), t("All containers are created again from the compose files. Data in volumes stays."), t("Recreate"))) {
            await this._call("recreate", { app, pull: false });
          }
          break;
        case "uninstall": {
          const folders = [`${this._state.apps_root}/${app}`, `${this._state.data_root}/${app}`];
          const dialog = await this._dialog(
            t("Remove {name}?", { name: appInfo.name }),
            `<div class="text">${t("The containers and networks of the app are removed.")}${requiredBy(appInfo)}</div>
             ${appInfo.store
               ? `<label class="toggle"><input type="checkbox" id="remove-data"> ${t("Also delete the app folder and its data")}</label>
                  <div id="delete-list" class="banner error" hidden>${icon("alert-outline")}<div class="grow text">${t("These folders are deleted. This can't be undone:")}
                    <ul class="list">${folders.map((f) => `<li><code>${esc(f)}</code></li>`).join("")}</ul></div></div>`
               : `<div class="muted hint">${t("The compose files and volumes stay, so it can be started again with <code>docker compose up -d</code>.")}</div>`}`,
            footer(t("Remove"), "yes", "primary"),
          );
          // red only when data is deleted, with the folders named
          dialog.oninput = (ev) => {
            if (ev.target.id !== "remove-data") return;
            dialog.querySelector("#delete-list").hidden = !ev.target.checked;
            dialog.querySelector("[data-r=yes]").classList.toggle("danger", ev.target.checked);
          };
          const answer = await this._ask(dialog, () => ({ remove_data: Boolean(dialog.querySelector("#remove-data")?.checked) }));
          if (answer) await this._call("uninstall", { app, ...answer });
          break;
        }
        case "logs":
          await this._showLogs(appInfo.name, appInfo.containers.map((c) => c.key));
          break;
        case "container-logs":
          await this._showLogs(container, [container]);
          break;
        case "container-restart":
          await this._call("container_restart", { container });
          break;
        case "settings":
          await this._settings(appInfo);
          break;
        case "about":
          await this._about(appInfo);
          break;
        case "optional-services":
          await this._optionalServices(appInfo);
          break;
        case "environment":
          await this._environment(appInfo);
          break;
        case "volumes":
          await this._volumes(appInfo);
          break;
        case "launcher":
          await this._call("manage", { app, launcher: !appInfo.launcher });
          break;
        case "managed": {
          const managed = !appInfo.managed;
          await this._call("manage", { app, managed });
          this._toast(t(managed ? "Checking {name} for updates…" : "{name} is no longer checked for updates", { name: appInfo.name }));
          break;
        }
        case "track": {
          const services = appInfo.containers
            .filter((c) => c.service && (c.service === service ? !c.tracked : c.tracked))
            .map((c) => c.service);
          await this._call("manage", { app, managed: true, services });
          break;
        }
        case "update-service":
          if (await this._confirm(t("Update {name}?", { name: service }), `<div class="versions"><span class="mono">${esc(service)}</span> → <span class="to">${esc(tag)}</span></div>
              ${esc(t("Only this service of {name} changes. If it's a database, back it up first.", { name: appInfo.name }))}`, t("Update"))) {
            await this._call("update_services", { app, services: [service], tag }, true);
          }
          break;
        case "cleanup": {
          const kinds = await this._cleanup();
          if (!kinds?.length) break;
          // one call for all: the server goes on when the page is closed or refreshed
          this._pruning = true;
          this._renderMain();
          let result;
          try {
            result = await this._call("prune", { kind: kinds }, true);
          } finally {
            this._pruning = false;
          }
          // what was removed before a failure stays removed: say so, and what failed
          const summary = t("Removed {n} items, freed {size}", { n: result?.removed ?? 0, size: bytes(result?.space_reclaimed ?? 0) });
          this._toast(result?.error ? `${summary}. ${result.error}` : summary);
          break;
        }
        case "install":
          await this._install(store);
          break;
        default:
          break;
      }
    } catch (err) {
      this._showError(err);
    } finally {
      this._pending.delete(key);
    }
    this._load();
  }

  // busy on the server (any browser), or an action of this page still runs; Home
  // Assistant's own app changes alone, as its update restarts Home Assistant
  _isBusy(app) {
    const changing = (a) => Boolean(a.busy) || this._pending.has(a.key);
    if (changing(app)) return true;
    const isSelf = (a) => a.containers.some((c) => c.is_self);
    const others = this._state.apps.filter((a) => a !== app && changing(a));
    return isSelf(app) ? others.length > 0 : others.some(isSelf);
  }

  // an update that is not skipped (skipping is kept by the update entity, as in Settings > Updates)
  _hasUpdate(app) {
    if (!app.update?.available) return false;
    const entity = this._entity(app, "update");
    const skipped = entity && this._hass.states[entity.entity_id]?.attributes.skipped_version;
    return !skipped || skipped !== app.update.latest;
  }

  // the app's update entity, by its translation key: entities the app declares
  // are on the same device
  _entity(app, domain) {
    // indexed once per registry version: a render asks for each app, and
    // Home Assistant can have thousands of entities
    const entities = this._hass.entities;
    if (this._entityIndexOf !== entities) {
      this._entityIndexOf = entities;
      this._entityIndex = new Map();
      for (const e of Object.values(entities)) {
        if (e.device_id && e.translation_key && e.entity_id.startsWith(`${e.translation_key}.`)) {
          this._entityIndex.set(`${e.device_id}|${e.translation_key}`, e);
        }
      }
    }
    return this._entityIndex.get(`${app.device_id}|${domain}`);
  }

  async _callEntity(domain, service, app, extra = {}) {
    const entity = this._entity(app, domain);
    if (!entity) throw new Error(`${domain} entity of ${app.name} not found`);
    await this._hass.callService(domain, service, { entity_id: entity.entity_id, ...extra }, undefined, false);
  }

  // --- dialogs ---

  // One dialog element is reused, one dialog at a time: a dialog asked for while
  // another is open waits until that one closes. Resolves with the dialog once
  // shown. Buttons carry `data-r`: close and no close the dialog, every other
  // value goes to this._dialogAction(r, button); closing calls this._dialogClosed().
  _dialog(title, body, buttons, wide = false) {
    return new Promise((resolve) => {
      this._dialogQueue.push(() => resolve(this._showDialog(title, body, buttons, wide)));
      if (!this._dialogShown) this._dialogQueue.shift()();
    });
  }

  _showDialog(title, body, buttons, wide) {
    const dialog = this.shadowRoot.getElementById("dialog");
    this._dialogShown = true;
    dialog.oninput = dialog.onchange = null;
    this._dialogAction = this._dialogClosed = null;
    // while a save runs the dialog stays open
    dialog.oncancel = (ev) => {
      if (this._saving) ev.preventDefault();
    };
    // the close event comes a moment after close(); the next dialog waits for it
    dialog.onclose = () => {
      // a browser lets a page block Escape only once in a row
      if (this._saving && this.isConnected) {
        dialog.showModal();
        return;
      }
      this._lockScroll(false);
      const closed = this._dialogClosed;
      this._dialogAction = this._dialogClosed = null;
      this._pendingConfirm?.(false);
      closed?.();
      this._dialogShown = false;
      this._dialogQueue.shift()?.();
    };
    dialog.onclick = (ev) => {
      const button = ev.target.closest("[data-r]");
      const r = button?.dataset.r;
      if (!r || this._saving) return;
      if (r === "close" || r === "no") dialog.close();
      else this._dialogAction?.(r, button);
    };
    dialog.className = wide ? "wide" : "";
    dialog.innerHTML = `<div class="head"><div class="name grow">${esc(title)}</div>
        <button class="icon-btn" data-r="close" aria-label="${t("Close")}" title="${t("Close")}">${icon("close")}</button></div>
      <div class="body">${body}</div>
      <div class="foot">${buttons}</div>`;
    dialog.showModal();
    this._lockScroll(true);
    return dialog;
  }

  // the page behind an open dialog stays where it is (the backdrop says it is
  // inactive); Home Assistant scrolls the document
  _lockScroll(on) {
    for (const element of [document.documentElement, document.body]) element.style.overflow = on ? "hidden" : "";
  }

  // resolves with onYes() on the yes button, null when the dialog is closed otherwise
  _ask(dialog, onYes) {
    return new Promise((resolve) => {
      this._dialogAction = (r) => {
        if (r !== "yes") return;
        resolve(onYes());
        dialog.close();
      };
      this._dialogClosed = () => resolve(null);
    });
  }

  // runs work with the dialog fields locked and the dialog kept open; it closes
  // on success and stays open (fields unlocked) when the work fails
  async _save(dialog, button, label, work) {
    // fields disabled before stay disabled afterwards
    const fields = [...dialog.querySelectorAll("input, select, button")].filter((field) => !field.disabled);
    const text = button.textContent;
    fields.forEach((field) => (field.disabled = true));
    button.textContent = t(label);
    this._saving = true;
    try {
      await work();
    } catch (err) {
      this._showError(err);
      fields.forEach((field) => (field.disabled = false));
      button.textContent = text;
      return false;
    } finally {
      this._saving = false;
    }
    // nothing else could open meanwhile: this is still the save's own dialog
    dialog.close();
    return true;
  }

  // what to remove, with the space each frees where Docker knows it; resolves the
  // prune kinds chosen, or null
  async _cleanup() {
    const disk = this._state?.disk;
    const items = [
      ["containers", "Stopped containers, except stopped apps", null],
      ["containers_apps", "Also stopped apps", null],
      ["images", "Dangling images", null],
      ["images_unused", "All unused images", disk?.images_reclaimable],
      ["volumes", "Unused volumes", disk?.volumes_reclaimable],
      ["networks", "Unused networks", null],
      ["build_cache", "Build cache", disk?.build_cache_size],
    ];
    const dialog = await this._dialog(
      t("Clean up"),
      `<div class="cleanup">${items
        .map(([kind, text, size]) => `<label class="toggle"><input type="checkbox" data-kind="${kind}" ${kind === "images" ? "checked" : ""}>
          <span class="text">${esc(t(text))}</span>${size ? `<span class="size">${bytes(size)}</span>` : ""}</label>`)
        .join("")}
       <div class="muted hint">${t("Volumes that a container uses, running or stopped, stay. So do the volumes of installed apps without containers. This can't be undone.")}</div></div>`,
      footer(t("Remove"), "yes", "primary danger"),
    );
    return this._ask(dialog, () => {
      const chosen = [...dialog.querySelectorAll("[data-kind]:checked")].map((i) => i.dataset.kind);
      // "also stopped apps" is the containers prune that includes them
      return chosen.includes("containers_apps") ? chosen.filter((k) => k !== "containers") : chosen;
    });
  }

  async _confirm(title, body, label, style = "primary") {
    const dialog = await this._dialog(title, `<div class="text">${body}</div>`, footer(esc(label), "yes", style));
    return this._ask(dialog, () => true);
  }

  async _confirmUpdate(app) {
    const update = app.update;
    const changes = update.changes
      .map(
        (s) => `<tr><td><b>${esc(s.service)}</b>${s.required ? ` <span class="chip warn">${t("required")}</span>` : ""}${s.held ? ` <span class="chip warn" title="${esc(t("Your compose.override.yaml sets this image. The store's version is {version}.", { version: s.held }))}">${esc(t("Your version · store has {version}", { version: s.held }))}</span>` : ""}<div class="muted mono">${esc(s.image)}</div></td>
          <td class="mono">${esc(s.current)}</td><td>→</td><td class="mono to"><b>${esc(s.latest)}</b></td></tr>`,
      )
      .join("");
    const kept = update.kept
      .map((s) => `<li><b>${esc(s.service)}</b> <span class="muted mono">${esc(s.image)}</span>${s.held ? ` <span class="chip warn">${esc(t("Your version · store has {version}", { version: s.held }))}</span>` : ""}${s.latest ? ` <span class="chip info">${esc(t("{version} available", { version: s.latest }))}</span>` : ""}</li>`)
      .join("");
    const body = `
      <div class="versions"><span class="from mono">${esc(update.installed)}</span>${icon("arrow-right")}<span class="to mono">${esc(update.latest)}</span></div>
      ${update.store ? `<h3>${t("Release notes")}</h3>` : ""}
      ${update.store && !update.release_notes ? `<div class="muted">${t("No release notes for this update.")}${update.homepage ? ` <a href="${esc(update.homepage)}" target="_blank" rel="noopener noreferrer">${t("Open the app's web page")} ${icon("open-in-new")}</a>` : ""}</div>` : ""}
      ${update.store && update.release_notes ? `<div class="md" id="release-notes"></div>` : ""}
      ${changes ? `<h3>${t("What changes")}</h3><div class="scroll"><table><tr><th>${t("Service")}</th><th>${t("Now")}</th><th></th><th>${t("New")}</th></tr>${changes}</table></div>` : ""}
      ${kept ? `<h3>${t("Stays as it is")}</h3><ul class="list">${kept}</ul>` : ""}
      ${app.containers.some((c) => c.is_self) ? `<div class="muted">${t("Home Assistant restarts on the new version; this page reconnects in about a minute.")}</div>` : ""}`;
    const dialog = await this._dialog(t("Update {name}", { name: app.name }), body, footer(`${icon("arrow-up")} ${t("Update")}`));
    markdown(dialog, "#release-notes", update.release_notes);
    return this._ask(dialog, () => true);
  }

  async _pick(title, text, options) {
    const dialog = await this._dialog(
      title,
      `<div class="muted">${esc(text)}</div><label>${t("Version")}</label><select id="pick">${options.map((o) => `<option>${esc(o)}</option>`).join("")}</select>`,
      footer(t("Roll back")),
    );
    return this._ask(dialog, () => dialog.querySelector("#pick").value);
  }

  async _settings(app) {
    const dialog = await this._dialog(
      t("Update settings · {name}", { name: app.name }),
      `<label>${t("Upstream compose URL (optional)")}</label>
       <input id="upstream" placeholder="https://github.com/org/app/releases/download/{version}/docker-compose.yml" value="${esc(app.upstream || "")}">
       <div class="muted hint">${t("With <code>&#123;version&#125;</code>. Services the new version needs (for example a newer cache) are then updated with the app. A new database major version puts the update on hold.")}</div>
       <label class="toggle"><input type="checkbox" id="db-minor" ${app.allow_db_minor ? "checked" : ""}> ${t("Allow database minor updates")}</label>
       <label>${t("Only tags matching (regular expression)")}</label><input id="include" class="mono" value="${esc(app.include || "")}">
       <label>${t("Ignore tags matching (regular expression)")}</label><input id="exclude" class="mono" value="${esc(app.exclude || "")}">`,
      footer(t("Save")),
    );
    const values = await this._ask(dialog, () => ({
      upstream: dialog.querySelector("#upstream").value,
      allow_db_minor: dialog.querySelector("#db-minor").checked,
      include: dialog.querySelector("#include").value,
      exclude: dialog.querySelector("#exclude").value,
    }));
    if (values) await this._call("manage", { app: app.key, managed: true, ...values });
  }

  async _about(app) {
    const about = await this._ws("app/about", { app: app.key });
    const link = (url, name, label) =>
      url ? `<a class="link-chip" href="${esc(url)}" target="_blank" rel="noopener">${icon(name)}${esc(t(label))}</a>` : "";
    const facts = [
      ["Version", app.version],
      ["Author", about.author],
      ["Store", about.repository || (about.repository_removed ? t("a removed repository") : "")],
    ].filter(([, value]) => value);
    const appIcon = app.icon ? `<img class="app-icon big" src="${esc(app.icon)}" alt="">` : `<div class="app-icon big">${icon("layers-outline")}</div>`;
    const dialog = await this._dialog(
      t("About"),
      `<div class="about">
        <div class="about-head">
          ${appIcon}
          <div class="grow">
            <div class="about-title">${esc(app.name)}${app.store && !app.web ? ` ${backgroundChip()}` : ""}</div>
            ${about.tagline ? `<div class="muted">${esc(about.tagline)}</div>` : ""}
            ${about.categories.length ? `<div class="tags">${about.categories.map((c) => `<span class="chip off">${esc(c)}</span>`).join("")}</div>` : ""}
          </div>
        </div>
        ${facts.length ? `<dl class="facts">${facts.map(([k, v]) => `<dt>${t(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : ""}
        <div class="links">
          ${app.web ? link(webUrl(app.web), "open-in-new", "Open app") : ""}
          ${link(about.website, "web", "Website")}
          ${link(about.project, "source-branch", "Source code")}
          ${link(about.repository_url, "store-outline", "Store repository")}
        </div>
        ${about.tips ? `<div class="notice tips">${icon("information-outline")}<div class="md grow" id="tips"></div></div>` : ""}
        ${about.listed
          ? `<div class="md about-text" id="description"></div>`
          : about.repository || about.repository_removed
          ? `<div class="muted">${t("The store no longer lists this app, so its description is not available.")}</div>`
          : ""}
        ${appSections(about, true)}
        ${about.ports.length ? `<div class="banner">${icon("lan")}<div class="grow">${t(about.ports.length > 1 ? "Exposed ports {ports}" : "Exposed port {ports}", { ports: about.ports.map((p) => `<code>${p}</code>`).join(", ") })}</div></div>` : ""}
        ${about.access.length ? `<div class="banner">${icon("shield-alert-outline")}<div class="grow">${esc(t("Access to the host, allowed on install:"))}<ul class="list">${about.access.map((a) => `<li>${esc(a)}</li>`).join("")}</ul></div></div>` : ""}
      </div>`,
      `<button class="btn primary" data-r="close">${t("Close")}</button>`,
      true,
    );
    markdown(dialog, "#tips", about.tips);
    markdown(dialog, "#description", about.description || about.tagline);
  }

  async _optionalServices(app) {
    const services = await this._ws("app/services", { app: app.key });
    const optional = services.some((s) => s.optional);
    const dialog = await this._dialog(
      t("Services · {name}", { name: app.name }),
      `${serviceList(services)}
       <div class="muted hint">${optional
         ? t("A service turned off is removed; its data stays for when it is turned on again. The choice is kept in compose.override.yaml.")
         : t("This app has no optional services. An app marks them with <code>x-docker-apps: &#123;optional: true&#125;</code> or a compose profile.")}</div>`,
      optional ? footer(t("Save")) : `<button class="btn primary" data-r="close">${t("Close")}</button>`,
    );
    this._dialogAction = async (r, button) => {
      if (r !== "yes") return;
      const chosen = chosenServices(dialog);
      const changed = Object.fromEntries(Object.entries(chosen).filter(([name, on]) => services.find((s) => s.name === name).on !== on));
      if (!Object.keys(changed).length) {
        dialog.close();
        return;
      }
      const needed = services.filter((s) => changed[s.name] === false && s.needed_by.length);
      if (needed.length && !(await this._confirmInline(dialog, esc(`${needed.map((s) => t("{name} is needed by {apps}", { name: s.name, apps: s.needed_by.join(", ") })).join("; ")}. ${t("Turn it off anyway?")}`)))) return;
      const saved = await this._save(dialog, button, "Saving…", () => this._call("set_services", { app: app.key, services: changed }));
      if (saved) this._toast(t("{name} services saved", { name: app.name }));
      this._load();
    };
  }

  // a question in the open dialog; resolves true on Yes. One at a time: a second
  // click on Save answers No to the question still open
  _confirmInline(dialog, text) {
    this._pendingConfirm?.(false);
    const box = document.createElement("div");
    box.className = "banner error";
    box.innerHTML = `${icon("alert-circle-outline")}<div class="grow text">${text}</div>
      <button class="btn" data-confirm="no">${t("No")}</button><button class="btn primary danger" data-confirm="yes">${t("Yes")}</button>`;
    dialog.querySelector(".body").append(box);
    box.scrollIntoView({ block: "nearest" });
    return new Promise((resolve) => {
      const answer = (yes) => {
        box.remove();
        this._pendingConfirm = null;
        resolve(yes);
      };
      this._pendingConfirm = answer;
      box.onclick = (ev) => {
        const choice = ev.target.closest("[data-confirm]")?.dataset.confirm;
        if (choice) answer(choice === "yes");
      };
    });
  }

  async _environment(app) {
    const { services, custom, changed } = await this._ws("app/environment", { app: app.key });
    const secret = /pass|secret|token|key/i;
    const removeButton = (r) =>
      `<button class="icon-btn small" data-r="${r}" title="${t("Remove")}" aria-label="${t("Remove")}">${icon("delete-outline")}</button>`;
    const newRow = (service) => `<div class="row" style="margin-top: 8px">
        <input class="mono" style="flex: 0 0 40%" data-new-key="${esc(service)}" placeholder="${t("NAME")}" aria-label="${t("Name of the new variable")}">
        <input class="mono grow" style="width: auto" data-new-value placeholder="${t("value")}" aria-label="${t("Value of the new variable")}">
        ${removeButton("drop-row")}</div>`;
    const sections = Object.entries(services)
      .map(
        ([service, env]) => `<h3>${esc(service)}</h3>${Object.entries(env)
          .map(
            ([key, value]) => `<div class="var"><label>${esc(key)}</label>
              <div class="row"><input class="mono grow" data-service="${esc(service)}" data-key="${esc(key)}"
                type="${secret.test(key) ? "password" : "text"}" value="${esc(value ?? "")}">
              ${secret.test(key) ? `<button class="icon-btn small" data-r="reveal" title="${t("Show")}" aria-label="${t("Show")}">${icon("eye-outline")}</button>` : ""}
              <button class="icon-btn small" data-r="copy-var" title="${t("Copy")}" aria-label="${t("Copy")}">${icon("content-copy")}</button>
              ${custom?.[service]?.includes(key) ? removeButton("remove-var") : ""}
              ${changed?.[service] && key in changed[service]
                ? `<button class="icon-btn small" data-r="reset-var" data-value="${esc(changed[service][key] ?? "")}"
                    title="${t("Reset to the app's value")}" aria-label="${t("Reset to the app's value")}">${icon("restore")}</button>`
                : ""}</div></div>`,
          )
          .join("") || `<div class="muted">${t("No variables. Add one to change the app's settings.")}</div>`}
          <button class="btn" data-r="add-var" data-service="${esc(service)}" style="margin-top: 12px">${icon("plus")} ${t("Add variable")}</button>`,
      )
      .join("");
    const removed = {};
    const dialog = await this._dialog(
      t("Settings & passwords · {name}", { name: app.name }),
      `<div class="muted">${t("Changes are kept in <code>compose.override.yaml</code>, so they stay after updates. Saving recreates the changed containers.")}</div>
       ${sections}`,
      footer(t("Save"), "save", "primary"),
    );
    this._dialogAction = async (r, button) => {
      if (r === "reveal") {
        const input = button.parentElement.querySelector("input");
        input.type = input.type === "password" ? "text" : "password";
        return;
      }
      if (r === "copy-var") {
        const input = button.parentElement.querySelector("input");
        this._toast(t((await copyText(input.value, dialog)) ? "Copied" : "Copy failed"));
        return;
      }
      if (r === "add-var") {
        button.insertAdjacentHTML("beforebegin", newRow(button.dataset.service));
        button.previousElementSibling.querySelector("input").focus();
        return;
      }
      if (r === "drop-row") {
        button.parentElement.remove();
        return;
      }
      if (r === "remove-var") {
        const input = button.parentElement.querySelector("input[data-key]");
        (removed[input.dataset.service] ??= []).push(input.dataset.key);
        button.closest(".var").remove();
        return;
      }
      if (r === "reset-var") {
        // shows the app's value; saving removes the user's value from the override
        const input = button.parentElement.querySelector("input[data-key]");
        (removed[input.dataset.service] ??= []).push(input.dataset.key);
        input.value = button.dataset.value;
        input.disabled = true;
        button.remove();
        return;
      }
      if (r !== "save") return;
      const changes = {};
      dialog.querySelectorAll("input[data-key]:not(:disabled)").forEach((input) => {
        if (input.value !== input.defaultValue) {
          (changes[input.dataset.service] ??= {})[input.dataset.key] = input.value;
        }
      });
      for (const input of dialog.querySelectorAll("input[data-new-key]")) {
        const key = input.value.trim();
        if (!key) continue;
        if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
          this._toast(t("{name} is not a valid variable name: use letters, digits and _", { name: key }));
          return;
        }
        const service = input.dataset.newKey;
        (changes[service] ??= {})[key] = input.parentElement.querySelector("[data-new-value]").value;
      }
      const touched = new Set([...Object.keys(changes), ...Object.keys(removed)]);
      if (!touched.size) {
        dialog.close();
        return;
      }
      const saved = await this._save(dialog, button, "Saving…", async () => {
        for (const service of touched) {
          await this._call("set_environment", {
            app: app.key,
            service,
            variables: changes[service] || {},
            remove: removed[service] || [],
          });
        }
      });
      if (saved) this._toast(t("{name} settings saved", { name: app.name }));
      this._load();
    };
  }

  async _volumes(app) {
    const info = await this._ws("app/volumes", { app: app.key });
    const names = Object.keys(info.services);
    const rows = Object.fromEntries(names.map((name) => [name, info.services[name].map((m) => ({ ...m }))]));
    const original = JSON.stringify(rows);
    const haConfig = info.suggestions.home_assistant.find((m) => m.target === "/config")?.source;
    let service = names[0];
    // grouped suggestions for the "Folder or volume" field
    const groups = [
      ["Home Assistant", info.suggestions.home_assistant.map((m) => ({ source: m.source, note: `Home Assistant ${m.target}` }))],
      [t("Docker volumes"), info.suggestions.volumes.map((v) => ({ source: v.source, note: v.app ? t("volume of {name}", { name: v.app }) : t("volume") }))],
      ...Object.entries(info.suggestions.apps)
        .filter(([key]) => key !== app.key)
        .map(([key, mounts]) => [t("Used by {name}", { name: key }), mounts.map((m) => ({ source: m.source, note: t("as {path}", { path: m.target }) }))]),
    ].filter(([, items]) => items.length);
    const mountIcon = (m) => {
      if (!m.source) return "help-circle-outline";
      return m.source.startsWith("/") ? "folder-outline" : "database-outline";
    };

    const dialog = await this._dialog(
      t("Folders & volumes · {name}", { name: app.name }),
      `<div class="muted">${t("Folders on the host and Docker volumes the app can use. Changes are kept in <code>compose.override.yaml</code>, so they stay after updates. Saving recreates the app.")}</div>
       ${names.length > 1 ? `<label>${t("Container")}</label><select id="service">${names.map((n) => `<option>${esc(n)}</option>`).join("")}</select>` : ""}
       <div id="mounts"></div>
       <div id="mount-notes"></div>
       <h3>${t("Add a folder or volume")}</h3>
       <div class="add">
         <div class="combo"><input id="source" class="mono" placeholder="${t("Folder on the host or Docker volume, e.g. /mnt/media")}" autocomplete="off"><div class="suggest" hidden></div></div>
         <input id="target" class="mono" placeholder="${t("Path in the app, e.g. /media")}">
         <div class="row"><label class="check grow"><input type="checkbox" id="read-only"> ${t("Read-only")}</label>
           <button class="btn" data-r="add">${icon("plus")} ${t("Add")}</button></div>
       </div>`,
      footer(t("Save"), "save"),
      true,
    );
    const $ = (selector) => dialog.querySelector(selector);
    const suggest = $(".suggest");

    const render = () => {
      const list = rows[service];
      $("#mounts").innerHTML = list.length
        ? list
            .map(
              (m, index) => `<div class="mount">
                ${icon(mountIcon(m))}
                <div class="paths"><div class="mono">${esc(m.source || t("(anonymous volume)"))}</div>
                  <div class="muted">${t("in the app:")} <span class="mono">${esc(m.target)}</span>${m.yours === false ? ` · <span title="${t("Comes with the app")}">${t("from app")}</span>` : ""}</div></div>
                <label class="check" ${m.added ? "" : `title="${t("Remove and add the folder again to change this")}"`}><input type="checkbox" data-index="${index}"
                  ${m.read_only ? "checked" : ""} ${m.added ? "" : "disabled"}> ${t("Read-only")}</label>
                ${m.yours === false
                  ? `<span class="icon-btn small" title="${t("Comes with the app, so it stays")}">${icon("lock-outline")}</span>`
                  : `<button class="icon-btn small" data-r="remove" data-index="${index}" title="${t("Remove")}" aria-label="${t("Remove")}">${icon("delete-outline")}</button>`}
              </div>`,
            )
            .join("")
        : `<div class="empty small">${t("No folders or volumes.")}</div>`;
      const seesConfig = haConfig && list.some((m) => m.source && (m.source === haConfig || m.source.startsWith(`${haConfig}/`)));
      $("#mount-notes").innerHTML = seesConfig
        ? `<div class="banner hold">${icon("alert-outline")}<div class="grow text">${t("The app can read and change your Home Assistant configuration, including <code>secrets.yaml</code>.")}</div></div>`
        : "";
    };

    const defaultTarget = (source) => {
      const name = source.replace(/\/+$/, "").split("/").pop() || "data";
      const base = info.workspaces[service] || "/mnt";
      return `${base.replace(/\/+$/, "")}/${name}`;
    };

    const showSuggestions = () => {
      const query = $("#source").value.toLowerCase();
      // a folder already chosen: the list goes, so the field below is in reach
      if (query && groups.some(([, items]) => items.some((i) => i.source.toLowerCase() === query))) {
        suggest.hidden = true;
        return;
      }
      const html = groups
        .map(([title, items]) => {
          const matches = items.filter((i) => !query || i.source.toLowerCase().includes(query) || i.note.toLowerCase().includes(query));
          return matches.length
            ? `<div class="group">${esc(title)}</div>${matches
                .map((i) => `<button type="button" data-pick="${esc(i.source)}"><span class="mono">${esc(i.source)}</span><span class="muted">${esc(i.note)}</span></button>`)
                .join("")}`
            : "";
        })
        .join("");
      suggest.innerHTML = html;
      suggest.hidden = !html;
      if (html) suggest.scrollIntoView({ block: "nearest" });
    };

    const addProblem = (source, target) => {
      if (!source) return "Choose a folder or a volume.";
      if (!target.startsWith("/") || target === "/") return "The path in the app must start with / and can't be / itself.";
      if (rows[service].some((m) => m.target === target)) return t("{path} is already used in this app.", { path: target });
      return "";
    };

    $("#source").addEventListener("focus", showSuggestions);
    $("#source").addEventListener("input", showSuggestions);
    $("#source").addEventListener("blur", () => (suggest.hidden = true));
    $("#source").addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !suggest.hidden) {
        ev.preventDefault();
        ev.stopPropagation();
        suggest.hidden = true;
      }
      // Enter: on to the path in the app, filled in from the folder
      if (ev.key === "Enter") {
        ev.preventDefault();
        suggest.hidden = true;
        const source = $("#source").value.trim();
        if (source && !$("#target").value.trim()) $("#target").value = defaultTarget(source);
        $("#target").focus();
      }
    });
    // mousedown keeps the focus in the field while a suggestion is picked
    suggest.addEventListener("mousedown", (ev) => {
      const pick = ev.target.closest("[data-pick]");
      if (!pick) return;
      ev.preventDefault();
      $("#source").value = pick.dataset.pick;
      if (!$("#target").value) $("#target").value = defaultTarget(pick.dataset.pick);
      suggest.hidden = true;
    });
    dialog.onchange = (ev) => {
      const { id, dataset } = ev.target;
      if (id === "service") {
        service = ev.target.value;
        render();
      } else if (dataset.index !== undefined) {
        rows[service][Number(dataset.index)].read_only = ev.target.checked;
      }
    };

    // the folder in the fields joins the list; false (with a message) when it can't
    const addTyped = () => {
      const source = $("#source").value.trim();
      const target = $("#target").value.trim() || (source ? defaultTarget(source) : "");
      const problem = addProblem(source, target);
      if (problem) {
        this._toast(t(problem));
        return false;
      }
      rows[service].push({ source, target, read_only: $("#read-only").checked, yours: true, added: true });
      $("#source").value = "";
      $("#target").value = "";
      $("#read-only").checked = false;
      render();
      return true;
    };

    render();
    this._dialogAction = async (r, button) => {
      if (r === "remove") {
        rows[service].splice(Number(button.dataset.index), 1);
        render();
      }
      if (r === "add" && addTyped()) dialog.querySelector(".unadded")?.remove();
      if (r !== "save") return;
      // a folder filled in but not added is not saved: the first Save warns, the
      // next one saves without it
      const typed = $("#source").value.trim() || $("#target").value.trim();
      const warning = dialog.querySelector(".unadded");
      if (typed && !warning) {
        const box = document.createElement("div");
        box.className = "banner hold unadded";
        box.setAttribute("role", "alert");
        box.innerHTML = `${icon("alert-outline")}<div class="grow text">${t(
          "{folder} is filled in but not added. Click Add, or Save again to save without it.",
          { folder: `<code>${esc(typed)}</code>` },
        )}</div>`;
        dialog.querySelector(".body").append(box);
        box.scrollIntoView({ block: "nearest" });
        return;
      }
      warning?.remove();
      const before = JSON.parse(original);
      const changed = names.filter((name) => JSON.stringify(rows[name]) !== JSON.stringify(before[name]));
      if (!changed.length) {
        dialog.close();
        return;
      }
      const saved = await this._save(dialog, button, "Saving…", async () => {
        for (const name of changed) {
          const volumes = rows[name].map(({ source, target, read_only }) => ({ source, target, read_only }));
          await this._call("set_volumes", { app: app.key, service: name, volumes });
        }
      });
      if (saved) this._toast(t("{name} folders saved", { name: app.name }));
      this._load();
    };
  }

  async _install(storeId) {
    const app = await this._ws("store/app", { app_id: storeId });
    const inputType = { password: "password", number: "number", email: "email", url: "url" };
    const fields = app.variables
      .filter((v) => v.type !== "random")
      .map((v) =>
        v.type === "boolean"
          ? `<label class="toggle"><input type="checkbox" data-var="${esc(v.key)}" ${String(v.default) === "true" ? "checked" : ""}> ${esc(v.label)}</label>`
          : `<label>${esc(v.label)}${v.required ? " *" : ""}</label>
             <input data-var="${esc(v.key)}" type="${inputType[v.type] || "text"}" value="${esc(v.default || "")}" ${v.required ? "required" : ""}>`,
      )
      .join("");
    const dialog = await this._dialog(
      t("Install {name}", { name: app.name }),
      `<div class="md" id="description"></div>
       ${app.tips ? `<h3>${t("Notes")}</h3><div class="md" id="tips"></div>` : ""}
       ${appSections(app)}
       <label>${t("Name (compose project)")}</label><input id="app-name" value="${esc((app.name_en || app.name).normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase().replace(/[^a-z0-9_-]+/g, "-").replace(/^-+|-+$/g, ""))}">
       ${app.web_port ? `<label>${t("Web port")}</label><input data-var="APP_PORT" type="number" value="${esc(app.ports.web_port || app.web_port)}">` : ""}
       <div id="ports"></div>
       ${fields}
       ${app.variables.some((v) => v.type === "random") ? `<div class="muted hint">${t("Passwords and secrets are generated.")}</div>` : ""}
       <div class="muted hint">${t("Files go to {apps}, data to {data}.", { apps: `<code>${esc(this._state.apps_root)}/&lt;name&gt;</code>`, data: `<code>${esc(this._state.data_root)}/&lt;name&gt;</code>` })}</div>`,
      footer(t("Install"), "install"),
    );
    markdown(dialog, "#description", app.description || app.tagline);
    markdown(dialog, "#tips", app.tips);
    const installButton = dialog.querySelector("[data-r=install]");
    // a data folder with files is used only when the user ticks it
    let lastPorts;
    let lastFirst;
    let useExisting = false;
    let existingFor = "";
    let allowAccess = false;
    let allowedKey = "[]";
    const showPorts = (ports, first = false) => {
      lastPorts = ports;
      lastFirst = first;
      const notes = [];
      let blocked = false;
      if (ports.web_port_taken && ports.web_port !== ports.requested_web_port) {
        notes.push(
          first
            ? ["info", esc(t("Port {port} is taken, so the free port {free} is filled in.", { port: ports.requested_web_port, free: ports.web_port }))]
            : ["bad", `${esc(t("Port {port} is taken.", { port: ports.requested_web_port }))} <button class="chip info" data-r="use-port" data-port="${ports.web_port}">${esc(t("Use {port}", { port: ports.web_port }))}</button>`],
        );
        blocked = !first;
      } else if (ports.web_port_taken) {
        notes.push(["bad", esc(t("Port {port} is taken. Choose another one.", { port: ports.requested_web_port }))]);
        blocked = true;
      }
      // ports besides the web port: reachable on the network, so worth seeing
      const others = (ports.ports || []).filter((p) => p !== ports.web_port && p !== ports.requested_web_port && !ports.busy.includes(p));
      if (others.length) {
        notes.push(["info", t(others.length > 1 ? "Exposed ports {ports}" : "Exposed port {ports}", { ports: others.map((p) => `<code>${p}</code>`).join(", ") })]);
      }
      if (ports.busy.length) {
        notes.push(["bad", esc(t("Port {ports} is used by another app or service, and {name} needs it, so it can't be installed.", { ports: ports.busy.join(", "), name: app.name }))]);
        blocked = true;
      }
      // a different folder with files is asked again
      if ((ports.existing_data || "") !== existingFor) useExisting = false;
      existingFor = ports.existing_data || "";
      if (ports.name_error) {
        notes.push(["bad", esc(ports.name_error).replace(/`([^`]+)`/g, "<code>$1</code>")]);
        blocked = true;
      } else if (ports.existing_data) {
        notes.push([
          useExisting ? "info" : "bad",
          `${t("The data folder {folder} already has files. Use them for this app, for data moved from another server or CasaOS? The app gets new passwords, so a database in it may not open with them. Removing the app with its data later deletes this folder.", { folder: `<code>${esc(ports.existing_data)}</code>` })}
           <label class="toggle"><input type="checkbox" id="use-existing" ${useExisting ? "checked" : ""}> ${t("Use the existing files")}</label>`,
        ]);
        blocked = blocked || !useExisting;
      } else if (ports.reinstall) {
        notes.push(["info", esc(t("An earlier install of {name} is in this folder. It is installed again with its passwords and settings.", { name: app.name }))]);
        // the earlier values replace the store defaults in fields not edited yet
        for (const [key, value] of Object.entries(ports.values || {})) {
          const input = dialog.querySelector(`[data-var="${CSS.escape(key)}"]`);
          if (input?.type === "checkbox" && input.checked === input.defaultChecked) input.checked = value.toLowerCase() === "true";
          else if (input && input.value === input.defaultValue) input.value = value;
        }
      }
      // a different list (another name moves the folders) is asked again
      const accessKey = JSON.stringify(ports.access || []);
      if (accessKey !== allowedKey) allowAccess = false;
      allowedKey = accessKey;
      if (ports.access?.length) {
        // access beyond its own folders and ports: the user decides
        notes.push([
          allowAccess ? "info" : "bad",
          `${esc(t("{name} asks for access to the host:", { name: app.name }))}<ul class="list">${ports.access.map((a) => `<li>${esc(a)}</li>`).join("")}</ul>
           <label class="toggle"><input type="checkbox" id="allow-access" ${allowAccess ? "checked" : ""}> ${t("I trust this app with this access")}</label>`,
        ]);
        blocked = blocked || !allowAccess;
      }
      dialog.querySelector("#ports").innerHTML = notes
        .map(([cls, text]) => `<div class="banner ${cls === "bad" ? "error" : ""}">${icon(cls === "bad" ? "alert-circle-outline" : "information-outline")}<div class="grow text">${text}</div></div>`)
        .join("");
      installButton.disabled = blocked;
    };
    showPorts(app.ports, true);
    let portTimer;
    let portCheck = 0; // only the newest port check may change the notes
    dialog.oninput = (ev) => {
      ev.target.classList.remove("invalid");
      if (ev.target.id === "use-existing" || ev.target.id === "allow-access") {
        if (ev.target.id === "use-existing") useExisting = ev.target.checked;
        else allowAccess = ev.target.checked;
        showPorts(lastPorts, lastFirst);
        return;
      }
      if (ev.target.dataset.var !== "APP_PORT" && ev.target.id !== "app-name") return;
      clearTimeout(portTimer);
      const port = Number(dialog.querySelector("[data-var=APP_PORT]")?.value) || undefined;
      const name = dialog.querySelector("#app-name").value.trim() || undefined;
      portTimer = setTimeout(async () => {
        const check = ++portCheck;
        try {
          const ports = await this._ws("store/ports", { app_id: storeId, web_port: port, name });
          if (check === portCheck && dialog.open) showPorts(ports);
        } catch (err) {
          this._showError(err);
        }
      }, PORT_CHECK_MS);
    };
    // a port check still on its way is dropped
    this._dialogClosed = () => {
      clearTimeout(portTimer);
      portCheck += 1;
    };
    this._dialogAction = async (r, button) => {
      if (r === "use-port") {
        const input = dialog.querySelector("[data-var=APP_PORT]");
        input.value = button.dataset.port;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        return;
      }
      if (r !== "install") return;
      const missing = [...dialog.querySelectorAll("input[required]")].filter((i) => !i.value.trim());
      missing.forEach((i) => i.classList.add("invalid"));
      if (missing.length) {
        missing[0].focus();
        return;
      }
      const values = {};
      dialog.querySelectorAll("[data-var]").forEach((i) => {
        if (i.type === "checkbox") values[i.dataset.var] = String(i.checked);
        else if (i.value !== "") values[i.dataset.var] = i.value;
      });
      const name = dialog.querySelector("#app-name").value;
      const installed = await this._save(dialog, button, "Installing…", () =>
        this._call("install", { store_app: storeId, name, values, services: chosenServices(dialog), use_existing_data: useExisting && Boolean(lastPorts?.existing_data), allow_host_access: allowAccess && Boolean(lastPorts?.access?.length), allowed_access: lastPorts?.access || [] }, true),
      );
      if (installed) {
        this._toast(t("{name} installed", { name: app.name }));
        this._setTab("apps");
      }
    };
  }

  async _showLogs(title, keys) {
    const dialog = await this._dialog(
      t("Logs · {name}", { name: title }),
      `<div class="toolbar">
         ${keys.length > 1 ? `<select id="log-container">${keys.map((k) => `<option>${esc(k)}</option>`).join("")}</select>` : ""}
         <label class="toggle"><input type="checkbox" id="log-follow" checked> ${t("Follow")}</label></div>
       <pre class="logs" id="log-output">${t("Loading…")}</pre>`,
      `<button class="btn" data-r="copy">${icon("content-copy")} ${t("Copy")}</button><button class="btn primary" data-r="close">${t("Close")}</button>`,
      true,
    );
    const output = dialog.querySelector("#log-output");
    const start = async (key) => {
      this._stopLogs();
      const gen = this._logGen;
      output.textContent = "";
      let lines = 0;
      let unsubscribe;
      try {
        unsubscribe = await this._hass.connection.subscribeMessage(
          (msg) => {
            if (msg.lines) {
              // the first batch is the tail: always show its end
              const atBottom = lines === 0 || output.scrollHeight - output.scrollTop - output.clientHeight < 40;
              output.textContent += `${msg.lines.join("\n").replace(ANSI_CODES, "")}\n`;
              lines += msg.lines.length;
              if (lines > LOG_LINES_MAX) {
                output.textContent = output.textContent.split("\n").slice(-LOG_LINES_KEEP).join("\n");
                lines = LOG_LINES_KEEP;
              }
              if (atBottom && dialog.querySelector("#log-follow").checked) output.scrollTop = output.scrollHeight;
            }
            if (msg.error) output.textContent += `\n[error] ${msg.error}\n`;
            if (msg.end) output.textContent += "\n[container stopped]\n";
          },
          { type: `${DOMAIN}/logs/subscribe`, container: key, tail: 300 },
        );
      } catch (err) {
        // for example a container removed meanwhile
        if (gen === this._logGen) output.textContent = `[error] ${errorText(err)}\n`;
        return;
      }
      // another container was chosen, or the dialog closed, while subscribing
      if (gen !== this._logGen) unsubscribe();
      else this._unsubLogs = unsubscribe;
    };
    dialog.onchange = (ev) => {
      if (ev.target.id === "log-container") start(ev.target.value);
    };
    this._dialogAction = async (r) => {
      if (r === "copy") this._toast(t((await copyText(output.textContent, dialog)) ? "Copied" : "Copy failed"));
    };
    this._dialogClosed = () => this._stopLogs();
    start(keys[0]);
  }

  _stopLogs() {
    this._logGen += 1;
    this._unsubLogs?.();
    this._unsubLogs = null;
  }
}

// the page can load the module again after Home Assistant restarts
if (!customElements.get("docker-apps-panel")) customElements.define("docker-apps-panel", DockerAppsPanel);
