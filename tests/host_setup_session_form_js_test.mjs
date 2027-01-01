// Offline controllable-clock regression suite for deploy/setup/setup.js & research.js.
// Zero external dependencies; synthetic credentials and in-memory DOM/fetch only.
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
    this._form = null;
    for (const [k, v] of Object.entries(attrs)) {
      this.setAttribute(k, v);
    }
    if (this.tagName === "FORM") {
      this.elements = createFormElementsProxy(this);
    }
  }

  get form() {
    if (this._form) return this._form;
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

  append(...nodes) {
    for (const node of nodes) {
      if (node instanceof FakeElement) {
        node.parentNode = this;
        this.children.push(node);
      }
    }
    if (this.tagName === "SELECT" && this.options.length && !this.options.some((o) => o.value === this.value)) {
      const def = this.options.find((o) => o.defaultSelected) || this.options[0];
      this.value = def.value;
    }
  }

  add(option) {
    this.append(option);
  }

  replaceChildren(...nodes) {
    for (const c of this.children) c.parentNode = null;
    this.children = [];
    if (this.tagName === "SELECT") this.value = "";
    this.append(...nodes);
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

  setSelectionRange(start, end) {
    this.selectionStart = start;
    this.selectionEnd = end;
  }

  showModal() {
    this.open = true;
  }

  close(val) {
    if (val !== undefined) this.returnValue = val;
    this.open = false;
    if (typeof this.onclose === "function") this.onclose();
  }

  reset() {
    if (this.tagName !== "FORM") return;
    for (const el of this._collectControls()) {
      if (el.type === "checkbox" || el.type === "radio") {
        el.checked = el.defaultChecked;
      } else if (el.type === "file") {
        el.files = [];
        el.value = "";
      } else if (el.tagName === "SELECT") {
        const def = el.options.find((o) => o.defaultSelected) || el.options[0];
        el.value = def ? def.value : "";
      } else {
        el.value = el.defaultValue;
      }
    }
  }

  _collectControls() {
    const controls = [];
    const seen = new Set();
    const walk = (node) => {
      for (const child of node.children) {
        if (["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(child.tagName)) {
          if (!seen.has(child)) {
            seen.add(child);
            controls.push(child);
          }
        }
        walk(child);
      }
    };
    walk(this);
    if (this.id && this.ownerDocument) {
      for (const el of this.ownerDocument._allElements()) {
        if (el.attributes.get("form") === this.id && !seen.has(el)) {
          seen.add(el);
          controls.push(el);
        }
      }
    }
    return controls;
  }

  matches(selector) {
    const s = selector.trim();
    if (s.startsWith("#")) return this.id === s.slice(1);
    if (s.startsWith(".")) return this.classList.contains(s.slice(1));
    const attrEq = s.match(/^([a-z0-9]*)?\[([a-zA-Z0-9_-]+)=["']?([^"'\]]+)["']?\]$/);
    if (attrEq) {
      const [, tag, attr, val] = attrEq;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      if (attr === "type") return this.type === val.toLowerCase();
      if (attr === "value") return this.value === val;
      if (attr === "name") return this.name === val;
      return this.getAttribute(attr) === val;
    }
    const attrOnly = s.match(/^([a-z0-9]*)?\[([a-zA-Z0-9_-]+)\]$/);
    if (attrOnly) {
      const [, tag, attr] = attrOnly;
      if (tag && this.tagName !== tag.toUpperCase()) return false;
      if (attr === "open") return !!this.open;
      return this.attributes.has(attr);
    }
    if (s === "button:not([type=button])") {
      return this.tagName === "BUTTON" && this.type !== "button";
    }
    return this.tagName === s.toUpperCase();
  }

  closest(selector) {
    let cur = this;
    while (cur) {
      if (cur.matches(selector)) return cur;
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

  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }

  dispatchEvent(event) {
    event.target = event.target || this;
    let cur = this;
    while (cur) {
      event.currentTarget = cur;
      const prop = cur["on" + event.type];
      if (typeof prop === "function") prop.call(cur, event);
      for (const fn of cur._listeners.get(event.type) || []) {
        fn.call(cur, event);
      }
      if (!event.bubbles) break;
      cur = cur.parentNode;
    }
    if (event.bubbles && this.ownerDocument) {
      this.ownerDocument._dispatchDocumentEvent(event);
    }
    return !event.defaultPrevented;
  }
}

function createFormElementsProxy(form) {
  return new Proxy([], {
    get(_, prop) {
      const list = form._collectControls();
      if (prop === Symbol.iterator) return () => list[Symbol.iterator]();
      if (prop === "length") return list.length;
      if (prop === "namedItem") return (name) => list.find((el) => el.name === name || el.id === name) || null;
      if (typeof prop === "string" && /^\d+$/.test(prop)) return list[Number(prop)];
      if (typeof prop === "string") {
        const match = list.find((el) => el.name === prop || el.id === prop);
        if (match) return match;
      }
      return Reflect.get(list, prop);
    },
  });
}

function parseAttributes(raw) {
  const attrs = {};
  const re = /([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
  let m;
  while ((m = re.exec(raw)) !== null) {
    attrs[m[1]] = m[2] ?? m[3] ?? m[4] ?? true;
  }
  return attrs;
}

class FakeDocument {
  constructor(html) {
    this.root = new FakeElement("document", {}, this);
    this.activeElement = null;
    this.visibilityState = "visible";
    this._listeners = new Map();
    this._byId = new Map();
    this._forms = [];
    this._parse(html);
  }

  _parse(html) {
    const voidTags = new Set(["meta", "link", "input", "br", "hr", "img", "source"]);
    const stack = [this.root];
    const tokenRe = /<(\/)?([a-zA-Z][a-zA-Z0-9]*)([^>]*)>|([^<]+)/g;
    let m;
    while ((m = tokenRe.exec(html)) !== null) {
      if (m[4]) {
        const parent = stack[stack.length - 1];
        if (parent && parent.tagName === "OPTION") parent.textContent += m[4];
        continue;
      }
      const closing = !!m[1];
      const tag = m[2].toLowerCase();
      const attrRaw = m[3] || "";
      if (closing) {
        for (let i = stack.length - 1; i > 0; i--) {
          if (stack[i].tagName === tag.toUpperCase()) {
            stack.length = i;
            break;
          }
        }
        continue;
      }
      const el = new FakeElement(tag, parseAttributes(attrRaw), this);
      if (el.id) this._byId.set(el.id, el);
      if (el.tagName === "FORM") this._forms.push(el);
      stack[stack.length - 1].append(el);
      if (!voidTags.has(tag) && !attrRaw.trim().endsWith("/")) {
        stack.push(el);
      }
    }
  }

  _allElements() {
    const out = [];
    const walk = (node) => {
      for (const c of node.children) {
        out.push(c);
        walk(c);
      }
    };
    walk(this.root);
    return out;
  }

  get forms() {
    return this._forms.filter((f) => f.parentNode !== null);
  }

  getElementById(id) {
    const cached = this._byId.get(id);
    if (cached && cached.parentNode !== null) return cached;
    return this._allElements().find((el) => el.id === id) || null;
  }

  querySelectorAll(selector) {
    return this.root.querySelectorAll(selector);
  }

  querySelector(selector) {
    return this.root.querySelector(selector);
  }

  createElement(tag) {
    return new FakeElement(tag, {}, this);
  }

  addEventListener(type, fn) {
    if (!this._listeners.has(type)) this._listeners.set(type, []);
    this._listeners.get(type).push(fn);
  }

  _dispatchDocumentEvent(event) {
    for (const fn of this._listeners.get(event.type) || []) {
      fn.call(this, event);
    }
  }
}

class FakeFormData {
  constructor(form) {
    this._entries = [];
    for (const el of form._collectControls()) {
      if (!el.name || el.disabled) continue;
      if ((el.type === "checkbox" || el.type === "radio") && !el.checked) continue;
      if (el.type === "file") {
        this._entries.push([el.name, el.files[0] || { name: "", size: 0, text: async () => "" }]);
      } else {
        this._entries.push([el.name, el.value]);
      }
    }
  }
  get(key) {
    const found = this._entries.find(([k]) => k === key);
    return found ? found[1] : null;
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

class FakeStorage {
  constructor() {
    this._map = new Map();
  }
  get length() {
    return this._map.size;
  }
  getItem(k) {
    return this._map.has(k) ? this._map.get(k) : null;
  }
  setItem(k, v) {
    this._map.set(String(k), String(v));
  }
  removeItem(k) {
    this._map.delete(k);
  }
  dump() {
    return Object.fromEntries(this._map);
  }
}

class FakeClock {
  constructor(startMs = 1_700_000_000_000) {
    this.nowMs = startMs;
    this._nextId = 1;
    this._timers = new Map();
  }

  setTimeout(fn, delay = 0) {
    const id = this._nextId++;
    this._timers.set(id, { id, fn, at: this.nowMs + Math.max(0, Number(delay)), interval: null });
    return id;
  }

  setInterval(fn, delay = 0) {
    const id = this._nextId++;
    const ms = Math.max(1, Number(delay));
    this._timers.set(id, { id, fn, at: this.nowMs + ms, interval: ms });
    return id;
  }

  clearTimeout(id) {
    this._timers.delete(id);
  }

  async advance(ms) {
    const target = this.nowMs + ms;
    while (true) {
      let next = null;
      for (const item of this._timers.values()) {
        if (item.at <= target && (!next || item.at < next.at || (item.at === next.at && item.id < next.id))) {
          next = item;
        }
      }
      if (!next) break;
      this.nowMs = next.at;
      if (next.interval !== null) {
        next.at += next.interval;
      } else {
        this._timers.delete(next.id);
      }
      next.fn();
      await flushMicrotasks();
    }
    this.nowMs = target;
    await flushMicrotasks();
  }
}

async function flushMicrotasks(rounds = 20) {
  for (let i = 0; i < rounds; i++) {
    await Promise.resolve();
  }
}

function makeStatus(overrides = {}) {
  const production = {
    databento: false,
    databento_license: "private-equities",
    eq_mini: false,
    eq_daily: false,
    eq_live: false,
    eq_l1: false,
    eq_mini_live_only: false,
    eq_start: "",
    eq_unmetered: false,
    eq_official: false,
    eq_definitions: "",
    eq_archive: false,
    eq_cross_device: false,
    eq_hosted_colab: false,
    ib: false,
    vx: false,
    indexes: [],
    initial_indexes: ["VIX", "SPX"],
    ib_lines: 100,
    ib_reserve: 5,
    ib_usage: 0,
    ib_futures: [],
    theta: "off",
    budget_gib: 32,
    external: false,
    cache: "",
    archive_ib: false,
    archive_theta: false,
    remote: false,
    macro_source: "",
    macro_license: "",
    macro_until: "",
    news_text: false,
    research_snapshot: false,
    research_folders: false,
    market_requests_enabled: false,
    market_requests_priority: 5,
    market_requests_ttl_days: 3,
    market_requests_new_history: false,
    market_requests_feedback: false,
    market_requests_folders: false,
    ib_cross_device: false,
    ib_hosted_colab: false,
    theta_cross_device: false,
    theta_hosted_colab: false,
    macro_cross_device: false,
    macro_hosted_colab: false,
    ib_license: "private-underlying",
    theta_license: "private-options",
    mini_default_start: "2023-03-28",
    source_states: { databento: "unconfigured", theta: "unconfigured", ib: "unconfigured" },
    databento_status: { symbols: 0, coverage: null },
    market_intent: {
      mode: "inactive",
      reason: "intent_pending",
      roots: {},
      diff: null,
      active: null,
      preview: null,
      checked: 0,
      applied: 0,
      can_rollback: false,
    },
    ...(overrides.production || {}),
  };
  const channel = (port) => ({
    armed: false,
    configured: false,
    probed: false,
    simulated: true,
    entities: [],
    onboarding: { state: "unconfigured", alias: null },
    worker: { mode: "off" },
    marketReadOnlyPort: port,
    executionPort: port + 100,
    subAccountCount: 0,
    activeFences: 0,
    quarantinedSymbols: 0,
    liveGrantMinutes: null,
  });
  return {
    revision: "rev-1",
    ibkr: false,
    theta: false,
    databento: false,
    smtp: false,
    drive: true,
    library: false,
    selected: false,
    manualSync: false,
    source: "replay",
    mode: null,
    legacyMode: null,
    marketChannel: null,
    gateway: "stopped",
    channelGateways: { paper: "stopped", live: "stopped" },
    channels: { paper: channel(4002), live: channel(4001) },
    signals: false,
    orders: false,
    auto: false,
    sdk: false,
    localFeed: false,
    ibFeedRetired: true,
    summary: null,
    failure: null,
    mail: { test: null, current: false, cooling: false },
    researchV4: null,
    ...overrides,
    production,
  };
}

function createHarness({ pathname = "/", fetchHandler }) {
  const clock = new FakeClock();
  const document = new FakeDocument(setupHtml);
  const localStorage = new FakeStorage();
  const sessionStorage = new FakeStorage();
  const logs = [];
  const navigated = [];
  const windowListeners = new Map();

  function FakeDate(...args) {
    if (args.length === 0) return new Date(clock.nowMs);
    return new Date(...args);
  }
  FakeDate.now = () => clock.nowMs;
  FakeDate.parse = Date.parse;
  FakeDate.UTC = Date.UTC;
  FakeDate.prototype = Date.prototype;

  function FakeOption(text, value = "") {
    const el = document.createElement("option");
    el.textContent = text;
    el.value = String(value);
    return el;
  }

  const sandbox = {
    document,
    location: {
      pathname,
      hash: "",
      replace(url) {
        navigated.push(url);
      },
      reload() {
        navigated.push("reload");
      },
    },
    localStorage,
    sessionStorage,
    FormData: FakeFormData,
    Option: FakeOption,
    Date: FakeDate,
    Intl,
    AbortController,
    AbortSignal,
    crypto: globalThis.crypto,
    confirm: () => true,
    setTimeout: (fn, ms) => clock.setTimeout(fn, ms),
    clearTimeout: (id) => clock.clearTimeout(id),
    setInterval: (fn, ms) => clock.setInterval(fn, ms),
    clearInterval: (id) => clock.clearTimeout(id),
    fetch: (url, init) => fetchHandler(url, init, clock),
    console: {
      log: (...a) => logs.push(a.join(" ")),
      warn: (...a) => logs.push(a.join(" ")),
      error: (...a) => logs.push(a.join(" ")),
    },
    addEventListener(type, fn) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(fn);
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(setupJs, sandbox, { filename: "setup.js" });
  vm.runInContext(researchJs, sandbox, { filename: "research.js" });

  function makeEvent(type, extra = {}) {
    return {
      type,
      bubbles: true,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...extra,
    };
  }

  function typeText(el, val) {
    el.focus();
    el.value = val;
    el.setSelectionRange(val.length, val.length);
    el.dispatchEvent(makeEvent("input"));
    el.dispatchEvent(makeEvent("change"));
  }

  function setCheck(el, checked) {
    el.focus();
    el.checked = checked;
    el.dispatchEvent(makeEvent("change"));
  }

  function setSelect(el, val) {
    el.focus();
    el.value = val;
    el.dispatchEvent(makeEvent("change"));
  }

  function setFile(el, name, content) {
    el.focus();
    el.files = [{ name, size: Buffer.byteLength(content), text: async () => content }];
    el.value = "C:\\fakepath\\" + name;
    el.dispatchEvent(makeEvent("change"));
  }

  function submitForm(form, submitter = null) {
    const ev = makeEvent("submit", { submitter });
    form.dispatchEvent(ev);
  }

  function clickEl(el) {
    el.dispatchEvent(makeEvent("pointerdown"));
    el.dispatchEvent(makeEvent("click"));
  }

  return {
    sandbox,
    clock,
    document,
    localStorage,
    sessionStorage,
    logs,
    navigated,
    typeText,
    setCheck,
    setSelect,
    setFile,
    submitForm,
    clickEl,
    makeEvent,
  };
}

function jsonResponse(status, body, headers = {}) {
  const lower = new Map(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), String(v)]));
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: {
      get: (name) => lower.get(name.toLowerCase()) ?? null,
    },
    async json() {
      return body;
    },
  };
}

// ============================================================================
// Test 1: Local :8091 minute-55 user interaction renews session past minute 60,
//         background 6s polling never renews, and idle expires strictly at 60m.
// ============================================================================
async function testLocalSessionRenewalAndStrictExpiry() {
  let serverExpiresAtMs = 0;
  let serverState = makeStatus({ revision: "rev-1" });
  const requests = [];
  const token = "local-session-token-1";

  const h = createHarness({
    pathname: "/",
    fetchHandler: async (url, init = {}, clock) => {
      const method = init.method || "GET";
      const headers = init.headers || {};
      const body = init.body ? JSON.parse(init.body) : null;
      requests.push({ url, method, headers, body, atMs: clock.nowMs });

      if (url === "/api/session" && method === "PUT") {
        assert.equal(headers.Authorization, "Bearer " + token);
        assert.equal(headers["X-Fertile-Background-Poll"], undefined);
        assert.equal(headers["X-Fertile-User-Action"], "1");
        if (clock.nowMs >= serverExpiresAtMs) {
          return jsonResponse(401, { error: "auth" });
        }
        serverExpiresAtMs = clock.nowMs + 3600_000;
        return jsonResponse(200, { expiresIn: 3600, expires_in: 3600 }, { "X-Admin-Session-Expires-In": 3600 });
      }

      if (url === "/api" && method === "POST") {
        if (body.action === "login") {
          serverExpiresAtMs = clock.nowMs + 3600_000;
          return jsonResponse(
            200,
            { session: token, expiresIn: 3600, expires_in: 3600, status: serverState },
            { "X-Admin-Session-Expires-In": 3600 }
          );
        }
        if (body.action === "logout") {
          serverExpiresAtMs = 0;
          return jsonResponse(200, {});
        }
        if (clock.nowMs >= serverExpiresAtMs) {
          return jsonResponse(401, { error: "auth" });
        }
        const isBg = headers["X-Fertile-Background-Poll"] === "1";
        const isUserAction = !isBg && (body.action !== "status" || headers["X-Fertile-User-Action"] === "1");
        if (isUserAction) {
          serverExpiresAtMs = clock.nowMs + 3600_000;
        }
        const remaining = Math.max(1, Math.ceil((serverExpiresAtMs - clock.nowMs) / 1000));
        if (body.action === "databento") {
          serverState = makeStatus({ revision: "rev-2", databento: true });
        }
        return jsonResponse(200, { status: serverState }, { "X-Admin-Session-Expires-In": remaining });
      }
      throw new Error("unexpected fetch " + method + " " + url);
    },
  });

  // Login
  const authForm = h.document.getElementById("auth");
  const authInput = authForm.elements.namedItem("key");
  authInput.value = "synthetic-admin-key-001";
  h.submitForm(authForm);
  await flushMicrotasks();
  assert.equal(authInput.value, "", "login input must be cleared immediately");
  assert.equal(h.document.getElementById("console").hidden, false);

  // Advance 16 minutes (960s) with only background 6s polling -> must still be logged in!
  await h.clock.advance(16 * 60 * 1000);
  assert.equal(h.document.getElementById("console").hidden, false, "must not lock out at 15 minutes");
  const bgPolls = requests.filter((r) => r.body?.action === "status");
  assert.ok(bgPolls.length >= 150, "expected repeated 6s background polls");
  assert.ok(bgPolls.every((r) => r.headers["X-Fertile-Background-Poll"] === "1"));
  assert.equal(requests.filter((r) => r.url === "/api/session").length, 0, "background polls must never trigger renewal");

  // Advance to minute 55 (total 55m = 3300s) with only background polling
  await h.clock.advance(39 * 60 * 1000);
  assert.equal(h.document.getElementById("console").hidden, false);
  assert.equal(requests.filter((r) => r.url === "/api/session").length, 0);

  // At minute 55, user types Databento API key -> immediately triggers PUT /api/session!
  const eqInput = h.document.getElementById("eqForm").elements.namedItem("key");
  h.typeText(eqInput, "db-secret-minute-55");
  await flushMicrotasks();
  const renewals = requests.filter((r) => r.url === "/api/session" && r.method === "PUT");
  assert.equal(renewals.length, 1, "minute-55 user input must renew session");

  // Advance 15 more minutes -> minute 70 (past original 60m expiry!)
  await h.clock.advance(15 * 60 * 1000);
  assert.equal(h.document.getElementById("console").hidden, false, "session must remain valid past original 60m deadline");
  assert.equal(eqInput.value, "db-secret-minute-55", "unsubmitted credential must survive background polling");

  // Submit at minute 70 -> succeeds and immediately clears password input!
  h.submitForm(h.document.getElementById("eqForm"));
  await flushMicrotasks();
  assert.equal(eqInput.value, "", "saved credential input must be cleared immediately with no echo");
  assert.equal(h.document.getElementById("eqKey").textContent, "凭据已保存");

  // Advance 1s after submit, put sensitive inputs into forms -> trailing renewal fires at +30s -> then stay idle 60m.
  await h.clock.advance(1000);
  const renewalsBeforeTrailing = requests.filter((r) => r.url === "/api/session").length;
  const thetaInput = h.document.getElementById("thetaForm").elements.namedItem("key");
  const connectFile = h.document.getElementById("connect").elements.namedItem("profile");
  h.typeText(thetaInput, "theta-unsubmitted-secret");
  h.setFile(connectFile, "drive.conf", "[setup]\ntype = drive\n");
  await h.clock.advance(30 * 1000); // trailing renewal fires at +30s from lastRenewAt -> expires 60m from then
  const renewalsBeforeIdle = requests.filter((r) => r.url === "/api/session").length;
  assert.equal(renewalsBeforeIdle, renewalsBeforeTrailing + 1, "trailing renewal must fire after throttle window");

  // Advance 59m50s idle (only 6s background polls) -> still valid, zero extra renewals
  await h.clock.advance(59 * 60 * 1000 + 50 * 1000);
  assert.equal(requests.filter((r) => r.url === "/api/session").length, renewalsBeforeIdle);
  assert.equal(h.document.getElementById("console").hidden, false);

  // Advance past 60m -> strictly expires and clears all sensitive inputs!
  await h.clock.advance(15 * 1000);
  assert.equal(h.document.getElementById("console").hidden, true, "must lock strictly at 60m idle");
  assert.equal(h.document.getElementById("login").hidden, false);
  assert.equal(thetaInput.value, "", "expired session must wipe unsubmitted secrets");
  assert.equal(connectFile.files.length, 0, "expired session must clear selected files");
  assert.equal(connectFile.value, "");
  assert.equal(h.localStorage.length, 0);
  assert.equal(h.sessionStorage.length, 0);
  assert.ok(!h.logs.join("\n").includes("theta-unsubmitted-secret"));
  assert.ok(!h.logs.join("\n").includes("db-secret-minute-55"));
}

// ============================================================================
// Test 2: Multi-round 6s background refresh preserves text, credentials, files,
//         checkboxes, selects, and focus; another tab updating revision triggers
//         explicit conflict banner, blocks silent overwrite, supports both
//         explicit overwrite (#conflictKeep) and discard/reload (#conflictReload).
// ============================================================================
async function testBackgroundRefreshPreservationAndCrossSessionConflict() {
  let serverState = makeStatus({
    revision: "rev-1",
    production: { budget_gib: 32, theta: "off", ib: false, ib_lines: 100, ib_reserve: 5 },
  });
  const writes = [];
  const token = "local-session-token-2";

  const h = createHarness({
    pathname: "/",
    fetchHandler: async (url, init = {}) => {
      const body = init.body ? JSON.parse(init.body) : null;
      if (url === "/api/session") {
        return jsonResponse(200, { expiresIn: 3600 }, { "X-Admin-Session-Expires-In": 3600 });
      }
      if (body.action === "login") {
        return jsonResponse(200, { session: token, expiresIn: 3600, status: serverState }, { "X-Admin-Session-Expires-In": 3600 });
      }
      if (body.action === "status" || body.action === "list") {
        return jsonResponse(200, { status: serverState, snapshots: [] }, { "X-Admin-Session-Expires-In": 3590 });
      }
      writes.push(body);
      if (body.revision !== serverState.revision) {
        return jsonResponse(400, { error: "changed" });
      }
      if (body.action === "databento") {
        serverState = makeStatus({ ...serverState, revision: "rev-3", databento: true });
      } else if (body.action === "production") {
        serverState = makeStatus({
          ...serverState,
          revision: "rev-saved",
          production: { ...serverState.production, ...body.args.value },
        });
      }
      return jsonResponse(200, { status: serverState }, { "X-Admin-Session-Expires-In": 3600 });
    },
  });

  // Login
  const authForm = h.document.getElementById("auth");
  authForm.elements.namedItem("key").value = "synthetic-key";
  h.submitForm(authForm);
  await flushMicrotasks();

  // Edit multiple forms: text/number, checkbox, select, file inputs, password credential, and stopFence
  const collectForm = h.document.getElementById("collectForm");
  const budgetInput = collectForm.elements.namedItem("budget_gib");
  const ibCheck = collectForm.elements.namedItem("ib");
  const thetaSelect = collectForm.elements.namedItem("theta");
  const ibLinesInput = collectForm.elements.namedItem("ib_lines");
  const legacyHist = h.document.getElementById("legacyHistory");
  const legacyRem = h.document.getElementById("legacyRemotes");
  const eqForm = h.document.getElementById("eqForm");
  const eqKey = eqForm.elements.namedItem("key");
  const connectFile = h.document.getElementById("connect").elements.namedItem("profile");
  const stopFence = h.document.getElementById("stopFence");
  const scopeSelect = h.document.getElementById("scope");
  const entityInput = h.document.getElementById("entityTarget").querySelector("input");

  h.typeText(budgetInput, "64");
  h.setCheck(ibCheck, true);
  h.setSelect(thetaSelect, "standard");
  h.setFile(legacyHist, "history.json", '{"v":1}');
  h.setFile(legacyRem, "remotes.conf", "[hist]\n");
  h.setFile(connectFile, "setup.conf", "[setup]\ntype = drive\n");
  h.setSelect(scopeSelect, "entity");
  h.typeText(entityInput, "acct-alpha");
  h.typeText(eqKey, "db-live-unsubmitted-key");
  eqKey.focus();
  eqKey.setSelectionRange(3, 12);

  // Run 4 rounds of 6-second background refresh (same revision, changing read-only status)
  for (let i = 1; i <= 4; i++) {
    serverState = makeStatus({
      ...serverState,
      revision: "rev-1",
      production: { ...serverState.production, databento_status: { symbols: i * 10, coverage: null } },
    });
    await h.clock.advance(6000);
  }

  // Assert ALL unsubmitted edits and active focus + selection range survived multiple 6s refreshes!
  assert.equal(budgetInput.value, "64");
  assert.equal(ibCheck.checked, true);
  assert.equal(thetaSelect.value, "standard");
  assert.equal(legacyHist.files[0].name, "history.json");
  assert.equal(legacyRem.files[0].name, "remotes.conf");
  assert.equal(connectFile.files[0].name, "setup.conf");
  assert.equal(scopeSelect.value, "entity");
  assert.equal(entityInput.value, "acct-alpha");
  assert.equal(eqKey.value, "db-live-unsubmitted-key");
  assert.equal(h.document.activeElement, eqKey, "active input focus must be preserved");
  assert.equal(eqKey.selectionStart, 3);
  assert.equal(eqKey.selectionEnd, 12);
  assert.equal(h.document.getElementById("conflictBanner").hidden, true);

  // Another tab updates server config revision (rev-1 -> rev-2): ib_lines=80 (clean), budget_gib=48 (dirty!)
  serverState = makeStatus({
    ...serverState,
    revision: "rev-2",
    production: { ...serverState.production, ib_lines: 80, budget_gib: 48, theta: "value" },
  });
  await h.clock.advance(6000);

  // Clean field updated, dirty fields & credentials & files & focus preserved, conflict banner shown!
  assert.equal(ibLinesInput.value, "80", "clean unedited field must update from server");
  assert.equal(budgetInput.value, "64", "dirty field must NOT be overwritten");
  assert.equal(ibCheck.checked, true, "dirty checkbox must NOT be overwritten");
  assert.equal(thetaSelect.value, "standard", "dirty select must NOT be overwritten");
  assert.equal(eqKey.value, "db-live-unsubmitted-key", "dirty credential must NOT be cleared");
  assert.equal(connectFile.files[0].name, "setup.conf", "selected file must NOT be cleared");
  assert.equal(h.document.activeElement, eqKey, "focus must remain preserved on conflict");
  assert.equal(h.document.getElementById("conflictBanner").hidden, false, "conflict banner must be visible");
  assert.match(h.document.getElementById("conflictDetail").textContent, /采集与存储/);
  assert.match(h.document.getElementById("conflictDetail").textContent, /Databento API Key/);

  // Attempting to submit conflicted #eqForm directly must be BLOCKED (no silent overwrite!)
  const writesBeforeBlock = writes.length;
  h.submitForm(eqForm);
  await flushMicrotasks();
  assert.equal(writes.length, writesBeforeBlock, "silent overwrite submit must be blocked while conflicted");
  assert.equal(eqKey.value, "db-live-unsubmitted-key", "blocked submit must keep local input");

  // User explicitly clicks "确认以当前输入覆盖保存" (#conflictKeep) -> conflict clears, local inputs kept
  h.clickEl(h.document.getElementById("conflictKeep"));
  await flushMicrotasks();
  assert.equal(h.document.getElementById("conflictBanner").hidden, true);
  assert.equal(eqKey.value, "db-live-unsubmitted-key");
  assert.equal(budgetInput.value, "64");

  // Now submitting #eqForm succeeds against rev-2 and clears its secret input!
  h.submitForm(eqForm);
  await flushMicrotasks();
  assert.equal(writes.length, writesBeforeBlock + 1);
  assert.equal(writes.at(-1).revision, "rev-2");
  assert.equal(eqKey.value, "", "secret input must clear immediately after successful save");

  // Now test race condition: another tab updates server to rev-4 BEFORE our next poll,
  // and user submits #collectForm with stale rev-3 -> server rejects with "changed"!
  serverState = makeStatus({
    ...serverState,
    revision: "rev-4",
    production: { ...serverState.production, budget_gib: 96, theta: "pro", ib_lines: 70 },
  });
  h.submitForm(collectForm);
  await flushMicrotasks();
  // Local inputs preserved, conflict banner re-appears!
  assert.equal(budgetInput.value, "64", "server changed conflict must preserve user input");
  assert.equal(thetaSelect.value, "standard");
  assert.equal(legacyHist.files[0].name, "history.json");
  assert.equal(h.document.getElementById("conflictBanner").hidden, false);

  // Now user clicks "放弃本地修改并加载最新配置" (#conflictReload) -> loads server values & resets dirty forms!
  h.clickEl(h.document.getElementById("conflictReload"));
  await flushMicrotasks();
  assert.equal(h.document.getElementById("conflictBanner").hidden, true);
  assert.equal(budgetInput.value, "96", "conflictReload must load latest server value");
  assert.equal(thetaSelect.value, "pro");
  assert.equal(ibLinesInput.value, "70");
  assert.equal(legacyHist.files.length, 0);
  assert.equal(scopeSelect.value, "global", "conflictReload must reset stopFence scope to global");
  assert.equal(h.document.getElementById("entityTarget").hidden, true);
  assert.equal(connectFile.files.length, 0);
  assert.equal(h.localStorage.length + h.sessionStorage.length, 0);
}

// ============================================================================
// Test 3: Same-site /manage/production/ (viaWeb) mode — capabilities expires_in,
//         PUT /api/v1/admin/session renewal at minute 55, secondary reconfirm
//         preserved, and logout clears all secrets & redirects cleanly.
// ============================================================================
async function testSameSiteViaWebRenewalAndLogout() {
  let csrf = "web-csrf-1";
  let serverExpiresAtMs = 0;
  let signedIn = true;
  let serverState = makeStatus({ revision: "web-rev-1" });
  const calls = [];

  const h = createHarness({
    pathname: "/manage/production/",
    fetchHandler: async (url, init = {}, clock) => {
      const method = init.method || "GET";
      const headers = init.headers || {};
      const body = init.body ? JSON.parse(init.body) : null;
      calls.push({ url, method, headers, body, atMs: clock.nowMs });

      if (url === "/api/v1/me/capabilities") {
        if (!signedIn || (serverExpiresAtMs && clock.nowMs >= serverExpiresAtMs)) {
          return jsonResponse(200, { subject: "anonymous" });
        }
        if (!serverExpiresAtMs) serverExpiresAtMs = clock.nowMs + 3600_000;
        const remaining = Math.max(1, Math.ceil((serverExpiresAtMs - clock.nowMs) / 1000));
        return jsonResponse(
          200,
          { subject: "admin", csrf_token: csrf, expires_in: remaining },
          { "X-Admin-Session-Expires-In": remaining }
        );
      }

      if (url === "/api/v1/admin/session" && method === "PUT") {
        assert.equal(headers["X-CSRF-Token"], csrf);
        assert.equal(headers["X-Fertile-Background-Poll"], undefined);
        if (!signedIn || clock.nowMs >= serverExpiresAtMs) {
          return jsonResponse(401, { error: "auth" });
        }
        csrf = "web-csrf-2";
        serverExpiresAtMs = clock.nowMs + 3600_000;
        return jsonResponse(
          200,
          { csrf_token: csrf, expires_in: 3600 },
          { "X-Admin-Session-Expires-In": 3600 }
        );
      }

      if (url === "/api/v1/admin/session" && method === "DELETE") {
        assert.equal(headers["X-CSRF-Token"], csrf);
        signedIn = false;
        serverExpiresAtMs = 0;
        return jsonResponse(204, {});
      }

      if (url === "./action" && method === "POST") {
        assert.equal(headers["X-CSRF-Token"], csrf);
        if (!signedIn || clock.nowMs >= serverExpiresAtMs) {
          return jsonResponse(401, { error: "auth" });
        }
        const isBg = headers["X-Fertile-Background-Poll"] === "1";
        if (!isBg && (body.action !== "status" || headers["X-Fertile-User-Action"] === "1")) {
          serverExpiresAtMs = clock.nowMs + 3600_000;
        }
        if (body.action === "databento") {
          assert.equal(body.confirmation, "second-factor-admin-key");
          serverState = makeStatus({ revision: "web-rev-2", databento: true });
        }
        const remaining = Math.max(1, Math.ceil((serverExpiresAtMs - clock.nowMs) / 1000));
        return jsonResponse(200, { status: serverState }, { "X-Admin-Session-Expires-In": remaining });
      }
      throw new Error("unexpected fetch " + method + " " + url);
    },
  });

  await flushMicrotasks();
  assert.equal(h.document.getElementById("console").hidden, false);
  const initialStatus = calls.find((c) => c.url === "./action" && c.body?.action === "status");
  assert.equal(initialStatus.headers["X-Fertile-Background-Poll"], "1");

  // Advance 55 minutes with only 6s background polls -> no PUT renewal yet, still active
  await h.clock.advance(55 * 60 * 1000);
  assert.equal(calls.filter((c) => c.url === "/api/v1/admin/session" && c.method === "PUT").length, 0);
  assert.equal(h.navigated.length, 0);

  // Switch configuration tab at minute 55 -> triggers PUT /api/v1/admin/session!
  h.clickEl(h.document.getElementById("collectionTab"));
  await flushMicrotasks();
  const putCalls = calls.filter((c) => c.url === "/api/v1/admin/session" && c.method === "PUT");
  assert.equal(putCalls.length, 1, "tab switch at minute 55 must trigger PUT /api/v1/admin/session");

  // Advance 15 more minutes -> minute 70 (past original 60m expiry!)
  await h.clock.advance(15 * 60 * 1000);
  assert.equal(h.navigated.length, 0, "renewed viaWeb session must remain valid past original 60m");

  // Submit sensitive action at minute 70 -> secondary verification modal must open!
  const eqInput = h.document.getElementById("eqForm").elements.namedItem("key");
  h.typeText(eqInput, "web-db-secret-key");
  h.submitForm(h.document.getElementById("eqForm"));
  await flushMicrotasks();
  const dialog = h.document.getElementById("reconfirm");
  assert.equal(dialog.open, true, "sensitive action must still require secondary confirmation");
  const confirmInput = h.document.getElementById("reconfirmForm").elements.namedItem("key");
  confirmInput.value = "second-factor-admin-key";
  dialog.close("confirm");
  await flushMicrotasks();
  assert.equal(eqInput.value, "", "saved key must be cleared immediately");
  assert.equal(confirmInput.value, "", "reconfirm password must be cleared immediately");

  // Fill another unsaved secret, then click logout -> cleared immediately and redirected to /
  const smtpPass = h.document.getElementById("smtpForm").elements.namedItem("password");
  h.typeText(smtpPass, "unsaved-smtp-secret");
  h.clickEl(h.document.getElementById("logout"));
  await flushMicrotasks();
  assert.equal(smtpPass.value, "", "logout must clear all unsubmitted secret fields");
  assert.equal(h.document.getElementById("console").hidden, true);
  assert.deepEqual(h.navigated, ["/"]);
  assert.equal(h.localStorage.length, 0);
  assert.equal(h.sessionStorage.length, 0, "completed logout must clear logout pending marker and hold zero secrets");
  assert.ok(!h.logs.join("\n").includes("unsaved-smtp-secret"));
  assert.ok(!h.logs.join("\n").includes("web-db-secret-key"));
}

await testLocalSessionRenewalAndStrictExpiry();
await testBackgroundRefreshPreservationAndCrossSessionConflict();
await testSameSiteViaWebRenewalAndLogout();
console.log("PASS setup.js 60m session renewal, background poll isolation, form preservation, conflict protection, and logout cleanup");
