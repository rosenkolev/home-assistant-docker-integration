// Runs the tests, opens the panel for them and uses it as a user would.

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// --- tests ---

const tests = [];
export const test = (name, run) => tests.push({ name, run });

// for JSON.stringify: the order of the keys doesn't matter
const sortKeys = (_, value) => {
  if (!value || typeof value !== "object" || Array.isArray(value)) return value;
  return Object.fromEntries(Object.entries(value).sort(([a], [b]) => (a < b ? -1 : 1)));
};

export function equal(actual, expected, what = "result") {
  const [is, wanted] = [actual, expected].map((value) => JSON.stringify(value, sortKeys));
  if (is !== wanted) throw new Error(`${what}\n  is       ${is}\n  expected ${wanted}`);
}

export function includes(text, ...parts) {
  for (const part of parts) if (!text.includes(part)) throw new Error(`"${part}" is not in: ${text}`);
}

export function excludes(text, ...parts) {
  for (const part of parts) if (text.includes(part)) throw new Error(`"${part}" should not be in: ${text}`);
}

// Runs the tests with ?only=text in their name, or all, and shows the result.
export async function run() {
  const only = new URL(location.href).searchParams.get("only") || "";
  const chosen = tests.filter(({ name }) => name.toLowerCase().includes(only.toLowerCase()));
  document.body.style.cssText = "display: flex; gap: 16px; margin: 0; font: 14px sans-serif";
  document.body.innerHTML = `<iframe style="border: 0; width: 700px; height: 900px; flex: none"></iframe>
    <div><h1></h1><pre style="white-space: pre-wrap; overflow-wrap: anywhere"></pre></div>`;
  const [frame, title, report] = ["iframe", "h1", "pre"].map((name) => document.querySelector(name));
  const failed = [];
  for (const [i, { name, run: runTest }] of chosen.entries()) {
    title.textContent = `${i + 1} of ${chosen.length}: ${name}`;
    try {
      await runTest();
      const { errors } = frame.contentWindow.fake;
      if (errors.length) throw new Error(`errors in the page: ${errors.join("; ")}`);
    } catch (err) {
      failed.push(`${name}\n  ${err.message}`);
      report.textContent = failed.join("\n\n");
    }
  }
  title.textContent = `${chosen.length - failed.length} passed, ${failed.length} failed`;
  document.title = title.textContent;
}

// --- reading the panel ---

const NOT_SHOWN = new Set(["style", "script", "option", "datalist"]);

// the nodes as the browser shows them: through shadow roots and slots
export function* shown(node) {
  yield node;
  if (node.nodeType !== Node.ELEMENT_NODE || NOT_SHOWN.has(node.localName)) return;
  const slotted = node.localName === "slot" ? node.assignedNodes() : [];
  for (const child of slotted.length ? slotted : (node.shadowRoot || node).childNodes) yield* shown(child);
}

const isVisible = (element) => element.checkVisibility({ visibilityProperty: true }) && element.getClientRects().length > 0;
const elementsIn = (root) => [...shown(root)].filter((node) => node.nodeType === Node.ELEMENT_NODE && isVisible(node));

export const textOf = (root) =>
  [...shown(root)]
    .filter((node) => node.nodeType === Node.TEXT_NODE && (!node.parentElement || isVisible(node.parentElement)))
    .map((node) => node.data)
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();

// the names a user knows a field by: its label, placeholder, key or chosen option
function namesOf(field) {
  const before = field.previousElementSibling;
  const label = field.closest("label") || (before?.localName === "label" ? before : null);
  const option = field.localName === "select" ? field.selectedOptions[0]?.text : "";
  return [label && textOf(label).replace(/ \*$/, ""), field.placeholder, field.getAttribute("aria-label"), field.name, option];
}

// disabled, or in a part that is locked while a dialog saves
export function isLocked(element) {
  if (element.matches(":disabled")) return true;
  for (let e = element; e; e = e.assignedSlot || e.parentElement || e.getRootNode().host) if (e.inert) return true;
  return false;
}

// --- using the panel ---

// Opens the panel in a new page. `options` change the made-up data: see
// fake-home-assistant.mjs.
export async function openPanel(options = {}) {
  const frame = document.querySelector("iframe");
  await new Promise((resolve) => {
    frame.onload = resolve;
    frame.src = `/panel?options=${encodeURIComponent(JSON.stringify(options))}`;
  });
  const { fake } = frame.contentWindow;
  for (let i = 0; i < 300 && !fake.panel; i += 1) await wait(10);
  if (!fake.panel) throw new Error(`the panel did not load: ${fake.errors.join("; ")}`);
  const page = new Page(frame.contentWindow);
  await page.settle();
  return page;
}

// The opened panel. Texts, buttons and fields are looked for in the open dialog, else in
// the whole panel. `card` looks only in the card of this app; `at` picks one of many
// with the same name (0 is the first, -1 the last).
class Page {
  constructor(window) {
    this.window = window;
    this.fake = window.fake;
    this.panel = window.fake.panel;
  }

  get dialog() {
    return elementsIn(this.panel).find((e) => e.localName === "dialog" && e.open);
  }

  card(name) {
    const card = elementsIn(this.panel).find((e) => e.classList.contains("card") && textOf(e).startsWith(name));
    if (!card) throw new Error(`no card: ${name}`);
    return card;
  }

  text({ card } = {}) {
    return textOf(card ? this.card(card) : this.dialog || this.panel);
  }

  // the buttons, links and folded titles with this text or tooltip
  buttons(label, { card } = {}) {
    const root = card ? this.card(card) : this.dialog || this.panel;
    return elementsIn(root).filter((e) => ["button", "a", "summary"].includes(e.localName) && [e.title, textOf(e)].includes(label));
  }

  field(name, { at = 0 } = {}) {
    const all = elementsIn(this.dialog || this.panel).filter((e) => ["input", "select"].includes(e.localName));
    const fields = all.filter((e) => namesOf(e).includes(name));
    // rows that can't be changed can have a field of the same name
    const usable = fields.filter((e) => !isLocked(e));
    const field = (usable.length ? usable : fields).at(at);
    if (!field) throw new Error(`no field: ${name}`);
    return field;
  }

  async click(label, { at = 0, card } = {}) {
    const button = this.buttons(label, { card }).at(at);
    if (!button) throw new Error(`no button: ${label}`);
    if (isLocked(button)) throw new Error(`disabled: ${label}`);
    button.focus();
    button.click();
    await this.settle();
  }

  // opens the ⋮ menu of an app and chooses from it
  async menu(card, item) {
    await this.click("More", { card });
    await this.click(item, { card });
  }

  async fill(name, value, where) {
    const field = this.field(name, where);
    field.focus();
    field.value = value;
    for (const type of ["input", "change"]) field.dispatchEvent(new this.window.Event(type, { bubbles: true, composed: true }));
    await this.settle();
  }

  // turns a switch on or off
  async toggle(name, where) {
    this.field(name, where).click();
    await this.settle();
  }

  async key(key) {
    this.focused.dispatchEvent(new this.window.KeyboardEvent("keydown", { key, bubbles: true, composed: true, cancelable: true }));
    await this.settle();
  }

  get focused() {
    let element = this.window.document.activeElement;
    while (element.shadowRoot?.activeElement) element = element.shadowRoot.activeElement;
    return element;
  }

  async until(done, what) {
    for (let i = 0; i < 100; i += 1) {
      if (done()) {
        await this.settle();
        return;
      }
      await wait(50);
    }
    throw new Error(`waited too long for: ${what}`);
  }

  // waits until the panel stops changing: after its calls, loads and renders
  async settle() {
    const look = () => [textOf(this.panel), ...elementsIn(this.panel).map((e) => [e.value, e.checked, e.disabled])].join("|");
    let before;
    for (let i = 0; i < 30; i += 1) {
      const now = look();
      // a closed dialog unlocks the page a moment later
      const closing = this.window.document.body.style.overflow === "hidden" && !this.dialog;
      if (now === before && !closing) return;
      before = now;
      await wait(60);
      // a covered window draws nothing: don't wait for it long
      const drawn = new Promise((resolve) => this.window.requestAnimationFrame(() => this.window.requestAnimationFrame(resolve)));
      await Promise.race([drawn, wait(300)]);
    }
  }
}
