// Offline regression tests for #312: disabling ThetaData / IBKR / Databento while
// preserving archive & legacy cross-device/hosted options, pinpointed save-failure
// field highlighting & server running-state display, and #306 dirty-state preservation.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const setupHtml = readFileSync(new URL("../deploy/setup/index.html", import.meta.url), "utf8");
const setupJs = readFileSync(new URL("../deploy/setup/setup.js", import.meta.url), "utf8");
const researchJs = readFileSync(new URL("../deploy/setup/research.js", import.meta.url), "utf8");

class ClassList {
  constructor() {
    this._set = new Set();
  }
  add(...names) {
    for (const n of names) this._set.add(n);
  }
  remove(...names) {
    for (const n of names) this._set.delete(n);
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this._set.has(name)) {
        this._set.delete(name);
        return false;
      }
      this._set.add(name);
      return true;
    }
    if (force) this._set.add(name);
    else this._set.delete(name);
    return !!force;
  }
  contains(name) {
    return this._set.has(name);
  }
}

class FakeElement {
  constructor(tagName, attrs = {}, doc = null) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = doc;
    this.attributes = new Map();
    this.dataset = {};
    this.classList = new ClassList();
    this.children = [];
    this.parentNode = null;
    this.hidden = false;
    this.disabled = false;
    this.required = false;
    this.open = false;
    this.textContent = "";
    this.placeholder = "";
    this.pattern = "";
    this.title = "";
    this.returnValue = "";
    this._listeners = new Map();
    this.id = "";
    this.name = "";
    this.type = this.tagName === "INPUT" ? "text" : this.tagName === "BUTTON" ? "submit" : "";
    this.value = "";
    this.defaultValue = "";
    this.checked = false;
    this.defaultChecked = false;
    this.defaultSelected = false;
    this.files = [];
    this.selectionStart = 0;
    this.selectionEnd = 0;
    this.scrolledIntoView = false;
    for (const [k, v] of Object.entries(attrs)) {
      this.setAttribute(k, v);
    }
    if (this.tagName === "FORM") {
      this.elements = createFormElementsProxy(this);
    }
  }

  get form() {
    const formId = this.attributes.get("form");
    if (formId && this.ownerDocument) return this.ownerDocument.getElementById(formId);
    let cur = this.parentNode;
    while (cur) {
      if (cur.tagName === "FORM") return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  get options() {
    return this.children.filter((c) => c.tagName === "OPTION");
  }

  setAttribute(key, value) {
    const str = value === true ? "" : String(value);
    this.attributes.set(key, str);
    if (key === "id") this.id = str;
    else if (key === "name") this.name = str;
    else if (key === "type") this.type = str.toLowerCase();
    else if (key === "value") {
      this.value = str;
      this.defaultValue = str;
    } else if (key === "checked") {
      this.checked = true;
      this.defaultChecked = true;
    } else if (key === "selected") {
      this.defaultSelected = true;
    } else if (key === "hidden") {
      this.hidden = true;
    } else if (key === "disabled") {
      this.disabled = true;
    } else if (key === "required") {
      this.required = true;
    } else if (key === "class") {
      for (const cls of str.split(/\s+/).filter(Boolean)) this.classList.add(cls);
    } else if (key.startsWith("data-")) {
      const camel = key.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = str;
    }
  }

  getAttribute(key) {
    return this.attributes.has(key) ? this.attributes.get(key) : null;
  }

  removeAttribute(key) {
    this.attributes.delete(key);
    if (key === "hidden") this.hidden = false;
    else if (key === "disabled") this.disabled = false;
    else if (key === "required") this.required = false;
  }

  appendChild(child) {
    if (typeof child === "string") {
      this.textContent += child;
      return child;
    }
    child.parentNode = this;
    this.children.push(child);
    if (this.ownerDocument) this.ownerDocument._indexSubtree(child);
    if (this.tagName === "SELECT" && child.tagName === "OPTION") {
      if (child.defaultSelected || this.options.length === 1) {
        this.value = child.value;
      }
    }
    return child;
  }

  append(...nodes) {
    for (const node of nodes) this.appendChild(node);
  }

  add(option) {
    this.appendChild(option);
  }

  replaceChildren(...nodes) {
    this.children = [];
    this.textContent = "";
    for (const node of nodes) this.appendChild(node);
    if (this.tagName === "SELECT") {
      const opts = this.options;
      const sel = opts.find((o) => o.defaultSelected) || opts[0];
      this.value = sel ? sel.value : "";
    }
  }

  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }

  focus() {
    if (this.ownerDocument) this.ownerDocument.activeElement = this;
  }

  scrollIntoView() {
    this.scrolledIntoView = true;
  }

  showModal() {
    this.open = true;
  }

  close(val) {
    this.open = false;
    if (val !== undefined) this.returnValue = val;
    if (typeof this.onclose === "function") this.onclose();
  }

  reset() {
    if (this.tagName !== "FORM") return;
    for (const el of collectFormControls(this)) {
      if (el.type === "checkbox" || el.type === "radio") {
        el.checked = el.defaultChecked;
      } else if (el.tagName === "SELECT") {
        const opts = el.options;
        const def = opts.find((o) => o.defaultSelected) || opts[0];
        el.value = def ? def.value : "";
      } else if (el.type === "file") {
        el.value = "";
        el.files = [];
      } else if (el.type !== "button" && el.type !== "submit") {
        el.value = el.defaultValue;
      }
    }
  }

  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }

  dispatchEvent(event) {
    event.target = event.target || this;
    event.currentTarget = this;
    const prop = this["on" + event.type];
    if (typeof prop === "function") prop.call(this, event);
    for (const fn of this._listeners.get(event.type) || []) fn.call(this, event);
    if (event.bubbles !== false && this.parentNode) {
      this.parentNode.dispatchEvent(event);
    } else if (event.bubbles !== false && this.ownerDocument) {
      this.ownerDocument.dispatchEvent(event);
    }
  }

  click() {
    if (this.disabled) return;
    this.dispatchEvent({ type: "click", target: this, preventDefault() {} });
  }

  matches(selector) {
    const sel = selector.trim();
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel.startsWith("[") && sel.endsWith("]")) {
      const inner = sel.slice(1, -1);
      const eq = inner.indexOf("=");
      if (eq < 0) return this.attributes.has(inner);
      const k = inner.slice(0, eq).trim();
      const v = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
      return this.attributes.get(k) === v;
    }
    if (sel === "button:not([type=button])") {
      return this.tagName === "BUTTON" && this.type !== "button";
    }
    if (sel === "details[open]") return this.tagName === "DETAILS" && !!this.open;
    const tagAttr = sel.match(/^([a-z]+)\[([a-z-]+)=["']?([^"'\]]+)["']?\]$/i);
    if (tagAttr) {
      return (
        this.tagName === tagAttr[1].toUpperCase() &&
        (this.attributes.get(tagAttr[2]) === tagAttr[3] || this[tagAttr[2]] === tagAttr[3])
      );
    }
    return this.tagName === sel.toUpperCase();
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches && cur.matches(selector)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }

  querySelectorAll(selector) {
    const out = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (child.matches(selector)) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }

  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
}

function collectFormControls(form) {
  const out = [];
  const walk = (node) => {
    for (const child of node.children) {
      if (["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(child.tagName)) {
        out.push(child);
      }
      walk(child);
    }
  };
  walk(form);
  if (form.id && form.ownerDocument) {
    const extra = form.ownerDocument.root.querySelectorAll(`[form="${form.id}"]`);
    for (const el of extra) {
      if (!out.includes(el)) out.push(el);
    }
  }
  return out;
}

function createFormElementsProxy(form) {
  const namedItem = (name) => {
    const controls = collectFormControls(form).filter((el) => el.name === name || el.id === name);
    if (controls.length === 0) return null;
    if (controls.length === 1) return controls[0];
    return controls;
  };
  return new Proxy(
    { namedItem },
    {
      get(target, prop) {
        if (prop === "namedItem") return namedItem;
        if (prop === Symbol.iterator) {
          return () => collectFormControls(form)[Symbol.iterator]();
        }
        if (prop === "length") return collectFormControls(form).length;
        if (typeof prop === "string" && /^\d+$/.test(prop)) {
          return collectFormControls(form)[Number(prop)];
        }
        if (typeof prop === "string") return namedItem(prop);
        return target[prop];
      },
    }
  );
}

class FakeFormData {
  constructor(form) {
    this._entries = [];
    for (const el of collectFormControls(form)) {
      if (!el.name || el.disabled) continue;
      if (el.type === "checkbox" || el.type === "radio") {
        if (el.checked) this._entries.push([el.name, el.value || "on"]);
      } else if (el.type === "file") {
        if (el.files && el.files[0]) this._entries.push([el.name, el.files[0]]);
      } else if (el.type !== "button" && el.type !== "submit") {
        this._entries.push([el.name, el.value]);
      }
    }
  }
  get(key) {
    const hit = this._entries.find(([k]) => k === key);
    return hit ? hit[1] : null;
  }
  getAll(key) {
    return this._entries.filter(([k]) => k === key).map(([, v]) => v);
  }
  has(key) {
    return this._entries.some(([k]) => k === key);
  }
  [Symbol.iterator]() {
    return this._entries[Symbol.iterator]();
  }
}

class FakeDocument {
  constructor() {
    this.root = new FakeElement("DOCUMENT", {}, this);
    this.activeElement = null;
    this.visibilityState = "visible";
    this._listeners = new Map();
    this._byId = new Map();
  }
  _indexSubtree(node) {
    if (node.id) this._byId.set(node.id, node);
    for (const child of node.children || []) this._indexSubtree(child);
  }
  get forms() {
    return this.root.querySelectorAll("form");
  }
  createElement(tag) {
    return new FakeElement(tag, {}, this);
  }
  getElementById(id) {
    const cached = this._byId.get(id);
    if (cached && cached.id === id) return cached;
    return this.root.querySelector("#" + id);
  }
  querySelectorAll(sel) {
    return this.root.querySelectorAll(sel);
  }
  querySelector(sel) {
    return this.root.querySelector(sel);
  }
  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }
  dispatchEvent(event) {
    for (const fn of this._listeners.get(event.type) || []) fn.call(this, event);
  }
}

function parseHtmlInto(doc, html) {
  const voidTags = new Set(["meta", "link", "input", "br", "hr", "img"]);
  const bodyMatch = html.match(/<body>([\s\S]*)<\/body>/i);
  const content = bodyMatch ? bodyMatch[1] : html;
  const body = doc.createElement("body");
  doc.root.appendChild(body);
  const stack = [body];
  const tokenRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9]+)\s*>|<([a-zA-Z0-9]+)((?:\s+[^<>]*?)?)\s*(\/?)>|([^<]+)/g;
  let match;
  while ((match = tokenRe.exec(content))) {
    const [, closeTag, openTag, attrStr, selfClose, textChunk] = match;
    if (closeTag) {
      const target = closeTag.toUpperCase();
      for (let i = stack.length - 1; i >= 1; i--) {
        if (stack[i].tagName === target) {
          stack.length = i;
          break;
        }
      }
    } else if (openTag) {
      const attrs = {};
      const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
      let am;
      while ((am = attrRe.exec(attrStr || ""))) {
        attrs[am[1]] = am[2] ?? am[3] ?? am[4] ?? true;
      }
      const el = new FakeElement(openTag, attrs, doc);
      stack[stack.length - 1].appendChild(el);
      if (!selfClose && !voidTags.has(openTag.toLowerCase())) {
        stack.push(el);
      }
    } else if (textChunk) {
      const parent = stack[stack.length - 1];
      if (parent.tagName === "OPTION") {
        parent.textContent += textChunk;
        if (!parent.attributes.has("value")) {
          parent.value = parent.textContent;
          parent.defaultValue = parent.textContent;
        }
      }
    }
  }
}

function makeFakeClock(initialMs = 1_700_000_000_000) {
  let now = initialMs;
  let nextId = 1;
  const timers = new Map();
  return {
    now: () => now,
    setTimeout(fn, delay = 0) {
      const id = nextId++;
      timers.set(id, { id, fn, at: now + Math.max(0, Number(delay) || 0), interval: null });
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
    setInterval(fn, delay = 0) {
      const id = nextId++;
      const step = Math.max(1, Number(delay) || 1);
      timers.set(id, { id, fn, at: now + step, interval: step });
      return id;
    },
    clearInterval(id) {
      timers.delete(id);
    },
    async advance(ms) {
      const target = now + ms;
      while (true) {
        let earliest = null;
        for (const t of timers.values()) {
          if (t.at <= target && (!earliest || t.at < earliest.at)) earliest = t;
        }
        if (!earliest) break;
        now = earliest.at;
        if (earliest.interval) earliest.at = now + earliest.interval;
        else timers.delete(earliest.id);
        earliest.fn();
        await flushMicrotasks();
      }
      now = target;
      await flushMicrotasks();
    },
  };
}

async function flushMicrotasks(turns = 32) {
  for (let i = 0; i < turns; i++) await Promise.resolve();
}

function makeProductionConfig(overrides = {}) {
  return {
    databento: true,
    databento_license: "private-equities",
    eq_archive: true,
    eq_mini: true,
    eq_summary: false,
    eq_mini_live_only: false,
    eq_daily: false,
    eq_live: true,
    eq_l1: false,
    eq_unmetered: true,
    eq_start: "2024-01-01",
    eq_definitions: "EXAMPLE,XNYS,etf,2024-01-01,,1710000000000000000,d1",
    eq_official: false,
    eq_cross_device: true,
    eq_hosted_colab: false,
    references_only: true,
    ib: true,
    ib_license: "private-underlying",
    indexes: [],
    ib_futures: [],
    ib_lines: 100,
    ib_reserve: 5,
    vx: false,
    theta: "pro",
    theta_license: "private-options",
    archive_ib: true,
    archive_theta: true,
    budget_gib: 32,
    macro_source: "",
    macro_license: "",
    macro_until: "",
    news_text: false,
    research_snapshot: true,
    ib_cross_device: true,
    ib_hosted_colab: true,
    theta_cross_device: true,
    theta_hosted_colab: true,
    macro_cross_device: false,
    macro_hosted_colab: false,
    market_requests_enabled: false,
    market_requests_new_history: false,
    market_requests_feedback: false,
    market_requests_priority: 1,
    market_requests_ttl_days: 1,
    drive_colab_enabled: false,
    mini_default_start: "",
    remote: true,
    external: false,
    market_request_sources: { databento: true, ibkr: true, thetadata: true },
    market_requests_folders: false,
    research_folders: true,
    source_states: { databento: "running", ib: "running", theta: "running" },
    initial_indexes: [],
    ib_usage: 0,
    ...overrides,
  };
}

function makeStatus(revision, productionOverrides = {}) {
  return {
    revision,
    source: "ib",
    mode: "paper",
    legacyMode: "paper",
    ibkr: true,
    theta: true,
    databento: true,
    drive: true,
    library: false,
    smtp: false,
    signals: false,
    orders: false,
    following: false,
    auto: false,
    localFeed: false,
    ibFeedRetired: true,
    sdk: true,
    manualSync: true,
    gateway: "ready",
    marketChannel: "paper",
    channelGateways: { paper: "ready", live: "stopped" },
    channels: {
      paper: {
        configured: true,
        armed: false,
        simulated: false,
        probed: false,
        liveGrantMinutes: null,
        marketReadOnlyPort: 4002,
        executionPort: 4003,
        subAccountCount: 0,
        activeFences: 0,
        quarantinedSymbols: 0,
        entities: [],
        onboarding: { state: "ready", alias: "P1" },
      },
      live: {
        configured: true,
        armed: false,
        simulated: false,
        probed: false,
        liveGrantMinutes: null,
        marketReadOnlyPort: 4001,
        executionPort: 4004,
        subAccountCount: 0,
        activeFences: 0,
        quarantinedSymbols: 0,
        entities: [],
        onboarding: { state: "ready", alias: "L1" },
      },
    },
    production: makeProductionConfig(productionOverrides),
  };
}

function bootConsole({ fetchImpl }) {
  const clock = makeFakeClock();
  const doc = new FakeDocument();
  parseHtmlInto(doc, setupHtml);
  const windowListeners = new Map();
  const FakeDate = class extends Date {
    constructor(...args) {
      if (args.length === 0) super(clock.now());
      else super(...args);
    }
    static now() {
      return clock.now();
    }
  };
  const sandbox = {
    document: doc,
    window: {
      addEventListener(type, fn) {
        if (!windowListeners.has(type)) windowListeners.set(type, []);
        windowListeners.get(type).push(fn);
      },
    },
    location: {
      pathname: "/",
      hash: "",
      replace() {},
      reload() {},
    },
    FormData: FakeFormData,
    Option: function Option(text, value = "") {
      const el = doc.createElement("option");
      el.textContent = text;
      el.value = value;
      el.defaultValue = value;
      return el;
    },
    Date: FakeDate,
    Intl,
    URL,
    AbortController,
    AbortSignal,
    setTimeout: clock.setTimeout,
    clearTimeout: clock.clearTimeout,
    setInterval: clock.setInterval,
    clearInterval: clock.clearInterval,
    confirm: () => true,
    fetch: fetchImpl,
    console,
  };
  sandbox.globalThis = sandbox;
  sandbox.window.BroadcastChannel = null;
  vm.createContext(sandbox);
  vm.runInContext(setupJs, sandbox, { filename: "setup.js" });
  vm.runInContext(researchJs, sandbox, { filename: "research.js" });
  return { doc, clock, sandbox };
}

function jsonResponse(status, body, headers = {}) {
  const lower = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), String(v)]));
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => lower[k.toLowerCase()] ?? null },
    async json() {
      return body;
    },
  };
}

async function loginLoopback(doc) {
  const authForm = doc.getElementById("auth");
  authForm.elements.namedItem("key").value = "synthetic-admin-key";
  authForm.dispatchEvent({ type: "submit", preventDefault() {} });
  await flushMicrotasks();
}

// 1. Disabling ThetaData with archive_theta + theta_cross_device + theta_hosted_colab checked
{
  let serverProd = makeProductionConfig();
  let revision = "rev-1";
  let submittedValue = null;
  const { doc } = bootConsole({
    fetchImpl: async (url, init) => {
      if (url === "/api/session") return jsonResponse(200, { expires_in: 3600 });
      const body = JSON.parse(init.body);
      if (body.action === "login") {
        return jsonResponse(200, { session: "tok-1", expires_in: 3600, status: makeStatus(revision, serverProd) });
      }
      if (body.action === "list") return jsonResponse(200, { snapshots: [] });
      if (body.action === "status") return jsonResponse(200, { status: makeStatus(revision, serverProd) });
      if (body.action === "production") {
        submittedValue = body.args.value;
        serverProd = {
          ...serverProd,
          ...submittedValue,
          source_states: {
            ...serverProd.source_states,
            theta: submittedValue.theta === "off" ? "unconfigured" : "running",
          },
        };
        revision = "rev-2";
        return jsonResponse(200, { status: makeStatus(revision, serverProd) });
      }
      throw new Error("unexpected action " + body.action);
    },
  });

  await loginLoopback(doc);
  const form = doc.getElementById("collectForm");
  const thetaSelect = form.elements.namedItem("theta");
  assert.equal(thetaSelect.value, "pro");
  assert.equal(form.elements.namedItem("archive_theta").checked, true);
  assert.equal(form.elements.namedItem("theta_cross_device").checked, true);
  assert.equal(form.elements.namedItem("theta_hosted_colab").checked, true);
  assert.equal(doc.getElementById("collectPausedHint").hidden, true);

  // Switch ThetaData to "off" WITHOUT unchecking archive_theta / theta_cross_device / theta_hosted_colab
  thetaSelect.value = "off";
  thetaSelect.dispatchEvent({ type: "change", target: thetaSelect });
  assert.equal(doc.getElementById("collectPausedHint").hidden, false);
  assert.match(doc.getElementById("collectPausedHint").textContent, /ThetaData 已设为「不采集」.*暂停.*保留/);

  form.dispatchEvent({ type: "submit", preventDefault() {} });
  await flushMicrotasks();

  assert.equal(submittedValue.theta, "off");
  assert.equal(submittedValue.archive_theta, true);
  assert.equal(submittedValue.theta_cross_device, true);
  assert.equal(submittedValue.theta_hosted_colab, true);
  assert.equal(doc.getElementById("collectError").hidden, true);
  assert.match(doc.getElementById("message").textContent, /已停用 ThetaData.*暂停.*保留/);
  assert.equal(doc.getElementById("collectPausedHint").hidden, false);
  assert.match(doc.getElementById("collectPausedHint").textContent, /ThetaData 当前已停用.*已暂停.*已保留/);
}

// 2. Disabling IBKR with archive_ib + ib_cross_device + ib_hosted_colab checked
{
  let serverProd = makeProductionConfig();
  let revision = "rev-1";
  let submittedValue = null;
  const { doc } = bootConsole({
    fetchImpl: async (url, init) => {
      if (url === "/api/session") return jsonResponse(200, { expires_in: 3600 });
      const body = JSON.parse(init.body);
      if (body.action === "login") {
        return jsonResponse(200, { session: "tok-2", expires_in: 3600, status: makeStatus(revision, serverProd) });
      }
      if (body.action === "list") return jsonResponse(200, { snapshots: [] });
      if (body.action === "status") return jsonResponse(200, { status: makeStatus(revision, serverProd) });
      if (body.action === "production") {
        submittedValue = body.args.value;
        serverProd = {
          ...serverProd,
          ...submittedValue,
          source_states: {
            ...serverProd.source_states,
            ib: submittedValue.ib ? "running" : "unconfigured",
          },
        };
        revision = "rev-2";
        return jsonResponse(200, { status: makeStatus(revision, serverProd) });
      }
      throw new Error("unexpected action " + body.action);
    },
  });

  await loginLoopback(doc);
  const form = doc.getElementById("collectForm");
  const ibBox = form.elements.namedItem("ib");
  ibBox.checked = false;
  ibBox.dispatchEvent({ type: "change", target: ibBox });
  assert.equal(doc.getElementById("collectPausedHint").hidden, false);
  assert.match(doc.getElementById("collectPausedHint").textContent, /IBKR 已设为停用.*暂停.*保留/);

  form.dispatchEvent({ type: "submit", preventDefault() {} });
  await flushMicrotasks();

  assert.equal(submittedValue.ib, false);
  assert.equal(submittedValue.archive_ib, true);
  assert.equal(submittedValue.ib_cross_device, true);
  assert.equal(submittedValue.ib_hosted_colab, true);
  assert.equal(submittedValue.theta, "pro");
  assert.equal(submittedValue.databento, true);
  assert.match(doc.getElementById("message").textContent, /已停用 IBKR.*暂停.*保留/);
  assert.match(doc.getElementById("collectPausedHint").textContent, /IBKR 当前已停用.*已暂停.*已保留/);
}

// 3. Save failure highlights exact field, shows server running state, preserves edits across 6s polls, and clears on fix
{
  let serverProd = makeProductionConfig({ ib_cross_device: false, ib_hosted_colab: false });
  let revision = "rev-1";
  let failOnce = true;
  const { doc, clock } = bootConsole({
    fetchImpl: async (url, init) => {
      if (url === "/api/session") return jsonResponse(200, { expires_in: 3600 });
      const body = JSON.parse(init.body);
      if (body.action === "login") {
        return jsonResponse(200, { session: "tok-3", expires_in: 3600, status: makeStatus(revision, serverProd) });
      }
      if (body.action === "list") return jsonResponse(200, { snapshots: [] });
      if (body.action === "status") return jsonResponse(200, { status: makeStatus(revision, serverProd) });
      if (body.action === "production") {
        if (failOnce) {
          failOnce = false;
          return jsonResponse(400, {
            error: "license",
            fields: ["ib_hosted_colab"],
            details: [
              {
                field: "ib_hosted_colab",
                label: "IBKR 允许托管计算",
                reason: "勾选「IBKR 允许托管计算」前须先勾选「IBKR 允许跨机研究」。",
                suggestion: "请先勾选「IBKR 允许跨机研究」，或取消勾选「IBKR 允许托管计算」。",
              },
            ],
            current_state: {
              saved: false,
              revision,
              active_sources: [
                { key: "databento", label: "Databento 美股与 ETF", enabled: true, state: "running", archiving: true },
                { key: "ib", label: "IBKR 参考行情", enabled: true, state: "running", archiving: true },
                { key: "theta", label: "ThetaData 期权（pro）", enabled: true, state: "running", archiving: true },
              ],
            },
          });
        }
        serverProd = { ...serverProd, ...body.args.value };
        revision = "rev-2";
        return jsonResponse(200, { status: makeStatus(revision, serverProd) });
      }
      throw new Error("unexpected action " + body.action);
    },
  });

  await loginLoopback(doc);
  const form = doc.getElementById("collectForm");
  const budget = form.elements.namedItem("budget_gib");
  const hosted = form.elements.namedItem("ib_hosted_colab");
  budget.value = "96";
  budget.dispatchEvent({ type: "input", target: budget });
  hosted.checked = true;
  hosted.dispatchEvent({ type: "change", target: hosted });

  form.dispatchEvent({ type: "submit", preventDefault() {} });
  await flushMicrotasks();

  // Error panel pinpoints exact field + server running state
  const errBox = doc.getElementById("collectError");
  assert.equal(errBox.hidden, false);
  assert.match(doc.getElementById("collectErrorTitle").textContent, /IBKR 允许托管计算/);
  assert.equal(doc.getElementById("collectErrorFields").children.length, 1);
  assert.match(doc.getElementById("collectErrorFields").children[0].textContent, /IBKR 允许托管计算.*IBKR 允许跨机研究/);
  assert.match(
    doc.getElementById("collectErrorRunning").textContent,
    /服务端当前仍按原配置运行.*Databento 美股与 ETF.*IBKR 参考行情.*ThetaData 期权（pro）.*本次修改未保存/
  );
  // Highlighted field & enclosing label
  assert.equal(hosted.classList.contains("fieldInvalid"), true);
  assert.equal(hosted.getAttribute("aria-invalid"), "true");
  assert.equal(hosted.closest("label").classList.contains("fieldInvalid"), true);
  assert.equal(hosted.scrolledIntoView, true);
  // Toast also pinpoints field (not vague generic text)
  assert.match(doc.getElementById("message").textContent, /IBKR 允许托管计算.*原配置仍在运行/);

  // Unsubmitted edits MUST survive multiple 6s background refreshes
  await clock.advance(18_000);
  assert.equal(budget.value, "96");
  assert.equal(hosted.checked, true);
  assert.equal(errBox.hidden, false);

  // Fixing the invalid field clears its fieldInvalid marker
  hosted.checked = false;
  hosted.dispatchEvent({ type: "change", target: hosted });
  assert.equal(hosted.classList.contains("fieldInvalid"), false);
  assert.equal(hosted.getAttribute("aria-invalid"), null);

  // Resubmitting succeeds and clears #collectError
  form.dispatchEvent({ type: "submit", preventDefault() {} });
  await flushMicrotasks();
  assert.equal(errBox.hidden, true);
  assert.equal(budget.value, "96");
}

// 4. Client-side pre-validation failure also pinpoints field & preserves unsubmitted edits + #306 conflict reload clears error
{
  let serverProd = makeProductionConfig({ research_snapshot: false });
  let revision = "rev-1";
  const { doc, clock } = bootConsole({
    fetchImpl: async (url, init) => {
      if (url === "/api/session") return jsonResponse(200, { expires_in: 3600 });
      const body = JSON.parse(init.body);
      if (body.action === "login") {
        return jsonResponse(200, { session: "tok-4", expires_in: 3600, status: makeStatus(revision, serverProd) });
      }
      if (body.action === "list") return jsonResponse(200, { snapshots: [] });
      if (body.action === "status") return jsonResponse(200, { status: makeStatus(revision, serverProd) });
      throw new Error("unexpected action " + body.action);
    },
  });

  await loginLoopback(doc);
  const form = doc.getElementById("collectForm");
  const reqBox = form.elements.namedItem("market_requests_enabled");
  const snapBox = form.elements.namedItem("research_snapshot");
  reqBox.checked = true;
  reqBox.dispatchEvent({ type: "change", target: reqBox });
  form.dispatchEvent({ type: "submit", preventDefault() {} });
  await flushMicrotasks();

  assert.equal(doc.getElementById("collectError").hidden, false);
  assert.equal(snapBox.classList.contains("fieldInvalid"), true);
  assert.match(doc.getElementById("collectErrorRunning").textContent, /服务端当前仍按原配置运行.*ThetaData/);
  assert.equal(reqBox.checked, true);

  // Another session updates revision -> #306 conflict banner preserves local edit
  revision = "rev-external";
  serverProd = makeProductionConfig({ research_snapshot: false, budget_gib: 64 });
  await clock.advance(6_000);
  assert.equal(doc.getElementById("conflictBanner").hidden, false);
  assert.equal(reqBox.checked, true);

  // Clicking #conflictReload clears #collectError and reloads server config
  doc.getElementById("conflictReload").click();
  await flushMicrotasks();
  assert.equal(doc.getElementById("collectError").hidden, true);
  assert.equal(snapBox.classList.contains("fieldInvalid"), false);
  assert.equal(reqBox.checked, false);
  assert.equal(form.elements.namedItem("budget_gib").value, "64");
}

console.log("PASS #312 disable-source archive preservation, pinpointed validation errors, and #306 dirty-state coordination");
