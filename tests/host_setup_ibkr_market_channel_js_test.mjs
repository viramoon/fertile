// Offline regression tests for #307: independent Paper/Live IBKR reference market selector,
// decoupling from top operating channel, confirmation & server readback truth,
// #306 background refresh & conflict coordination, and 3-layer IBKR collection status.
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
      this._entries.push([el.name, el.value]);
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
      if (next.interval !== null) next.at += next.interval;
      else this._timers.delete(next.id);
      next.fn();
      await flushMicrotasks();
    }
    this.nowMs = target;
    await flushMicrotasks();
  }
}

async function flushMicrotasks(rounds = 20) {
  for (let i = 0; i < rounds; i++) await Promise.resolve();
}

function makeChannel(port, overrides = {}) {
  return {
    armed: false,
    configured: true,
    probed: false,
    simulated: false,
    entities: [],
    onboarding: { state: "ready", alias: port === 4002 ? "paper-entity-1" : "live-entity-1" },
    worker: { mode: "off" },
    marketReadOnlyPort: port,
    executionPort: port + 100,
    subAccountCount: 1,
    activeFences: 0,
    quarantinedSymbols: 0,
    liveGrantMinutes: null,
    ...overrides,
  };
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
    source_states: { databento: "unconfigured", theta: "unconfigured", ib: "ready" },
    databento_status: { symbols: 0, coverage: null },
    reference_status: null,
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
  return {
    revision: "rev-1",
    ibkr: true,
    theta: false,
    databento: false,
    smtp: false,
    drive: false,
    library: false,
    selected: false,
    manualSync: false,
    source: "replay",
    mode: "paper",
    legacyMode: null,
    marketChannel: "paper",
    gateway: "ready",
    channelGateways: { paper: "ready", live: "ready", ...(overrides.channelGateways || {}) },
    channels: {
      paper: makeChannel(4002, overrides.channels?.paper),
      live: makeChannel(4001, overrides.channels?.live),
    },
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
    channels: {
      paper: makeChannel(4002, overrides.channels?.paper),
      live: makeChannel(4001, overrides.channels?.live),
    },
    channelGateways: { paper: "ready", live: "ready", ...(overrides.channelGateways || {}) },
    production,
  };
}

function jsonResponse(status, body, headers = {}) {
  const lower = new Map(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), String(v)]));
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => lower.get(name.toLowerCase()) ?? null },
    async json() {
      return body;
    },
  };
}

function createHarness({ pathname = "/", fetchHandler, confirmHandler }) {
  const clock = new FakeClock();
  const document = new FakeDocument(setupHtml);
  const localStorage = new FakeStorage();
  const sessionStorage = new FakeStorage();
  const confirmCalls = [];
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
    location: { pathname, hash: "", replace() {}, reload() {} },
    localStorage,
    sessionStorage,
    FormData: FakeFormData,
    Option: FakeOption,
    Date: FakeDate,
    Intl,
    AbortController,
    AbortSignal,
    crypto: globalThis.crypto,
    confirm: (msg) => {
      confirmCalls.push(msg);
      return confirmHandler ? confirmHandler(msg) : true;
    },
    setTimeout: (fn, ms) => clock.setTimeout(fn, ms),
    clearTimeout: (id) => clock.clearTimeout(id),
    setInterval: (fn, ms) => clock.setInterval(fn, ms),
    clearInterval: (id) => clock.clearTimeout(id),
    fetch: (url, init) => fetchHandler(url, init, clock),
    console,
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

  function getMarketRadio(ch) {
    const form = document.getElementById("marketChannelForm");
    return Array.from(form.elements).find((el) => el.type === "radio" && el.name === "marketChannel" && el.value === ch);
  }

  function pickMarketRadio(ch) {
    const form = document.getElementById("marketChannelForm");
    const target = getMarketRadio(ch);
    assert.ok(target && !target.disabled, `radio ${ch} must be enabled`);
    for (const el of form.elements) {
      if (el.type === "radio" && el.name === "marketChannel") el.checked = el === target;
    }
    target.focus();
    target.dispatchEvent(makeEvent("change"));
  }

  function selectTopChannel(ch) {
    const sel = document.getElementById("channel");
    sel.value = ch;
    sel.dispatchEvent(makeEvent("change"));
  }

  function submitMarketForm() {
    document.getElementById("marketChannelForm").dispatchEvent(makeEvent("submit"));
  }

  function clickEl(el) {
    el.dispatchEvent(makeEvent("pointerdown"));
    el.dispatchEvent(makeEvent("click"));
  }

  return {
    document,
    clock,
    confirmCalls,
    getMarketRadio,
    pickMarketRadio,
    selectTopChannel,
    submitMarketForm,
    clickEl,
    makeEvent,
  };
}

// ============================================================================
// Test 1: Paper -> Live while top operating channel stays Paper,
//         and reverse Live -> Paper while top operating channel stays Live.
// ============================================================================
async function testIndependentPaperLiveSwitchingBothDirections() {
  let serverState = makeStatus({ revision: "rev-1", marketChannel: "paper" });
  const requests = [];

  const h = createHarness({
    pathname: "/",
    fetchHandler: async (url, init = {}) => {
      const body = init.body ? JSON.parse(init.body) : null;
      requests.push({ url, body });
      if (url === "/api/session") return jsonResponse(200, { expiresIn: 3600 }, { "X-Admin-Session-Expires-In": 3600 });
      if (body.action === "login") {
        return jsonResponse(200, { session: "tok-1", expiresIn: 3600, status: serverState }, { "X-Admin-Session-Expires-In": 3600 });
      }
      if (body.action === "status") {
        return jsonResponse(200, { status: serverState }, { "X-Admin-Session-Expires-In": 3590 });
      }
      if (body.action === "ibkr-channel" && body.args.market === true) {
        assert.equal(body.revision, serverState.revision);
        serverState = makeStatus({
          ...serverState,
          revision: serverState.revision + "-next",
          marketChannel: body.args.channel,
          mode: body.args.channel,
        });
        return jsonResponse(200, { status: serverState }, { "X-Admin-Session-Expires-In": 3600 });
      }
      throw new Error("unexpected " + JSON.stringify(body));
    },
  });

  // Login
  const auth = h.document.getElementById("auth");
  auth.elements.namedItem("key").value = "admin-key";
  auth.dispatchEvent(h.makeEvent("submit"));
  await flushMicrotasks();

  // Initial state: top #channel = paper, active marketChannel = paper, BOTH radios enabled!
  assert.equal(h.document.getElementById("channel").value, "paper");
  assert.equal(h.getMarketRadio("paper").disabled, false);
  assert.equal(h.getMarketRadio("live").disabled, false, "Live radio must be enabled even while top channel is Paper");
  assert.equal(h.getMarketRadio("paper").checked, true);
  assert.equal(h.document.getElementById("setMarketChannel").disabled, true);
  assert.match(h.document.getElementById("marketPaperStatus").textContent, /已配置凭据.*只读网关已就绪.*当前生效/);
  assert.match(h.document.getElementById("marketLiveStatus").textContent, /已配置凭据.*只读网关已就绪/);
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Paper（只读）/);
  assert.match(h.document.getElementById("ibCollectSource").textContent, /行情通道 · Paper（只读）/);

  // Pick Live radio directly WITHOUT touching top #channel (which stays Paper!)
  h.pickMarketRadio("live");
  assert.equal(h.document.getElementById("channel").value, "paper", "picking Live market must never alter top channel");
  assert.match(h.document.getElementById("marketChannelPending").textContent, /待保存选择：Live.*从「Paper」切换为「Live」/);
  assert.equal(h.document.getElementById("setMarketChannel").disabled, false);
  assert.match(h.document.getElementById("setMarketChannel").textContent, /更换通道.*Live/);

  // Submit -> confirmation must state direction Paper -> Live, top #channel remains Paper!
  h.submitMarketForm();
  await flushMicrotasks();
  assert.match(h.confirmCalls.at(-1), /从「Paper」切换为「Live」/);
  assert.equal(serverState.marketChannel, "live");
  assert.equal(h.document.getElementById("channel").value, "paper", "submitting Live market must keep top channel Paper");
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Live（只读）/);
  assert.match(h.document.getElementById("ibCollectSource").textContent, /行情通道 · Live（只读）/);
  assert.equal(h.document.getElementById("setMarketChannel").disabled, true);

  // Reverse: set top #channel to Live, then switch reference market from Live back to Paper
  h.selectTopChannel("live");
  assert.equal(h.document.getElementById("channel").value, "live");
  assert.equal(h.getMarketRadio("live").checked, true, "changing top channel must not alter market selector");
  h.pickMarketRadio("paper");
  h.submitMarketForm();
  await flushMicrotasks();
  assert.match(h.confirmCalls.at(-1), /从「Live」切换为「Paper」/);
  assert.equal(serverState.marketChannel, "paper");
  assert.equal(h.document.getElementById("channel").value, "live", "switching market to Paper must keep top channel Live");
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Paper（只读）/);
  assert.match(h.document.getElementById("ibCollectSource").textContent, /行情通道 · Paper（只读）/);
}

// ============================================================================
// Test 2: Single unconfigured channel explains reason and blocks selection,
//         while configured channel stays selectable regardless of top channel.
// ============================================================================
async function testUnconfiguredChannelReasonAndSimulatedMode() {
  let serverState = makeStatus({
    revision: "rev-u1",
    marketChannel: null,
    channels: {
      paper: { configured: true, onboarding: { state: "ready", alias: "paper-a" } },
      live: { configured: false, onboarding: { state: "unconfigured", alias: null } },
    },
    channelGateways: { paper: "ready", live: "stopped" },
  });
  let marketRequests = 0;

  const h = createHarness({
    pathname: "/",
    fetchHandler: async (url, init = {}) => {
      const body = init.body ? JSON.parse(init.body) : null;
      if (body?.action === "login") return jsonResponse(200, { session: "tok-u", expiresIn: 3600, status: serverState });
      if (body?.action === "status") return jsonResponse(200, { status: serverState });
      if (body?.action === "ibkr-channel" && body.args.market) marketRequests++;
      return jsonResponse(400, { error: "account" });
    },
  });

  const auth = h.document.getElementById("auth");
  auth.elements.namedItem("key").value = "admin-key";
  auth.dispatchEvent(h.makeEvent("submit"));
  await flushMicrotasks();

  // Switch top #channel to Live (which is unconfigured) -> Paper market radio MUST STILL be enabled!
  h.selectTopChannel("live");
  assert.equal(h.getMarketRadio("paper").disabled, false);
  assert.equal(h.getMarketRadio("live").disabled, true);
  assert.match(h.document.getElementById("marketLiveStatus").textContent, /未配置凭据/);
  assert.match(h.document.getElementById("marketChannelReason").textContent, /Live 不可选：未配置凭据/);

  // Even if someone forces radio value to live and submits, client blocks with reason and sends zero requests
  h.getMarketRadio("paper").checked = false;
  h.getMarketRadio("live").checked = true;
  h.submitMarketForm();
  await flushMicrotasks();
  assert.equal(marketRequests, 0, "unconfigured channel must never be submitted");
  assert.match(h.document.getElementById("message").textContent, /Live 不可选：未配置凭据/);

  // Replay/simulated mode disables both with explicit reason
  serverState = makeStatus({
    revision: "rev-sim",
    marketChannel: null,
    channels: {
      paper: { configured: true, simulated: true },
      live: { configured: true, simulated: true },
    },
  });
  await h.clock.advance(6000);
  assert.equal(h.getMarketRadio("paper").disabled, true);
  assert.equal(h.getMarketRadio("live").disabled, true);
  assert.match(h.document.getElementById("marketChannelReason").textContent, /回放演练/);
  assert.equal(h.document.getElementById("setMarketChannel").disabled, true);
}

// ============================================================================
// Test 3: Cancel confirm, cancel viaWeb reconfirm, server error, and readback
//         mismatch NEVER falsely report switched.
// ============================================================================
async function testCancelFailureAndReadbackMismatchNeverMisreport() {
  let allowConfirm = false;
  let serverBehavior = "ok";
  let serverState = makeStatus({ revision: "rev-c1", marketChannel: "paper" });
  let submitCount = 0;

  const h = createHarness({
    pathname: "/manage/production/",
    confirmHandler: () => allowConfirm,
    fetchHandler: async (url, init = {}) => {
      if (url === "/api/v1/me/capabilities") {
        return jsonResponse(200, { subject: "admin", csrf_token: "csrf-c", expires_in: 3600 });
      }
      if (url === "/api/v1/admin/session") {
        return jsonResponse(200, { csrf_token: "csrf-c", expires_in: 3600 });
      }
      const body = JSON.parse(init.body);
      if (body.action === "status") return jsonResponse(200, { status: serverState });
      if (body.action === "ibkr-channel" && body.args.market) {
        submitCount++;
        if (serverBehavior === "busy") {
          return jsonResponse(409, { error: "busy" });
        }
        if (serverBehavior === "mismatch") {
          // Server unexpectedly returns paper instead of live
          return jsonResponse(200, { status: serverState });
        }
        serverState = makeStatus({ ...serverState, revision: "rev-c2", marketChannel: body.args.channel });
        return jsonResponse(200, { status: serverState });
      }
      throw new Error("unexpected " + url);
    },
  });

  await flushMicrotasks();

  // Pick Live radio
  h.pickMarketRadio("live");

  // 3a: Cancel directional confirm dialog -> zero requests, still Paper
  allowConfirm = false;
  h.submitMarketForm();
  await flushMicrotasks();
  assert.equal(submitCount, 0);
  assert.match(h.document.getElementById("message").textContent, /已取消切换.*Paper/);
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Paper（只读）/);
  assert.equal(h.getMarketRadio("live").checked, true, "pending choice preserved after cancel");

  // 3b: Accept directional confirm, then CANCEL #reconfirm secondary verification -> zero requests, not switched
  allowConfirm = true;
  h.submitMarketForm();
  await flushMicrotasks();
  const dialog = h.document.getElementById("reconfirm");
  assert.equal(dialog.open, true, "viaWeb market switch must require secondary confirmation");
  dialog.close("");
  await flushMicrotasks();
  assert.equal(submitCount, 0);
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Paper（只读）/);
  assert.doesNotMatch(h.document.getElementById("message").textContent, /已从.*切换为/);

  // 3c: Server returns 409 busy -> shows error, never falsely reports switched
  serverBehavior = "busy";
  h.submitMarketForm();
  await flushMicrotasks();
  h.document.getElementById("reconfirmForm").elements.namedItem("key").value = "admin-key";
  dialog.close("confirm");
  await flushMicrotasks();
  assert.equal(submitCount, 1);
  assert.equal(h.document.getElementById("message").classList.contains("bad"), true);
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Paper（只读）/);

  // 3d: Server readback mismatch (returns paper when live was requested) -> never misreports switched!
  serverBehavior = "mismatch";
  h.submitMarketForm();
  await flushMicrotasks();
  h.document.getElementById("reconfirmForm").elements.namedItem("key").value = "admin-key";
  dialog.close("confirm");
  await flushMicrotasks();
  assert.equal(submitCount, 2);
  assert.equal(h.document.getElementById("message").classList.contains("bad"), true);
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Paper（只读）/);
}

// ============================================================================
// Test 4: Background 6s refresh preserves pending market selection & focus;
//         cross-session revision change triggers #306 conflict banner, blocks
//         silent overwrite, supports #conflictKeep and #conflictReload.
// ============================================================================
async function testBackgroundRefreshAndConflictCoordination() {
  let serverState = makeStatus({ revision: "rev-1", marketChannel: "paper" });
  const writes = [];

  const h = createHarness({
    pathname: "/",
    fetchHandler: async (url, init = {}) => {
      const body = init.body ? JSON.parse(init.body) : null;
      if (url === "/api/session") return jsonResponse(200, { expiresIn: 3600 });
      if (body.action === "login") return jsonResponse(200, { session: "tok-4", expiresIn: 3600, status: serverState });
      if (body.action === "status") return jsonResponse(200, { status: serverState });
      writes.push(body);
      if (body.revision !== serverState.revision) return jsonResponse(400, { error: "changed" });
      serverState = makeStatus({ ...serverState, revision: "rev-3", marketChannel: body.args.channel });
      return jsonResponse(200, { status: serverState });
    },
  });

  const auth = h.document.getElementById("auth");
  auth.elements.namedItem("key").value = "admin-key";
  auth.dispatchEvent(h.makeEvent("submit"));
  await flushMicrotasks();

  // Select Live radio (pending) and focus it
  h.pickMarketRadio("live");
  const liveRadio = h.getMarketRadio("live");
  assert.equal(h.document.activeElement, liveRadio);

  // 3 rounds of 6-second background refresh (same revision) -> pending Live and focus preserved!
  for (let i = 0; i < 3; i++) {
    await h.clock.advance(6000);
  }
  assert.equal(liveRadio.checked, true, "pending market selection must survive 6s background refreshes");
  assert.equal(h.document.activeElement, liveRadio, "focus on radio must be preserved");
  assert.equal(h.document.getElementById("conflictBanner").hidden, true);

  // Another session updates revision (rev-1 -> rev-2) -> conflict banner shown, silent overwrite blocked!
  serverState = makeStatus({ ...serverState, revision: "rev-2", marketChannel: "paper" });
  await h.clock.advance(6000);
  assert.equal(h.document.getElementById("conflictBanner").hidden, false);
  assert.match(h.document.getElementById("conflictDetail").textContent, /IBKR 参考行情通道/);
  assert.equal(liveRadio.checked, true, "conflict must preserve user pending choice");

  // Direct submit blocked while conflicted
  h.submitMarketForm();
  await flushMicrotasks();
  assert.equal(writes.length, 0, "conflicted marketChannelForm must block silent overwrite");

  // Clicking #conflictReload discards local pending Live and reloads server Paper
  h.clickEl(h.document.getElementById("conflictReload"));
  await flushMicrotasks();
  assert.equal(h.document.getElementById("conflictBanner").hidden, true);
  assert.equal(h.getMarketRadio("paper").checked, true);
  assert.equal(liveRadio.checked, false);

  // Repeat conflict, then use #conflictKeep to explicitly confirm overwriting against rev-2b!
  h.pickMarketRadio("live");
  serverState = makeStatus({ ...serverState, revision: "rev-2b", marketChannel: "paper" });
  await h.clock.advance(6000);
  assert.equal(h.document.getElementById("conflictBanner").hidden, false);
  h.clickEl(h.document.getElementById("conflictKeep"));
  await flushMicrotasks();
  assert.equal(h.document.getElementById("conflictBanner").hidden, true);
  assert.equal(liveRadio.checked, true);

  h.submitMarketForm();
  await flushMicrotasks();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].revision, "rev-2b");
  assert.equal(writes[0].args.channel, "live");
  assert.match(h.document.getElementById("marketChannel").textContent, /行情通道 · Live（只读）/);
}

// ============================================================================
// Test 5: Collection & Storage panel distinguishes 3 IBKR states cleanly:
//         read-only connection readiness, collection enabled switch, actual reception.
// ============================================================================
async function testCollectionPanelThreeLayerStatus() {
  let serverState = makeStatus({
    revision: "rev-s1",
    marketChannel: "live",
    channelGateways: { paper: "stopped", live: "ready" },
    production: { ib: false, reference_status: null },
  });

  const h = createHarness({
    pathname: "/",
    fetchHandler: async (url, init = {}) => {
      const body = init.body ? JSON.parse(init.body) : null;
      if (body?.action === "login") return jsonResponse(200, { session: "tok-5", expiresIn: 3600, status: serverState });
      return jsonResponse(200, { status: serverState });
    },
  });

  const auth = h.document.getElementById("auth");
  auth.elements.namedItem("key").value = "admin-key";
  auth.dispatchEvent(h.makeEvent("submit"));
  await flushMicrotasks();

  // Layer combo 1: Live ready, collection disabled -> not collecting
  assert.match(h.document.getElementById("ibCollectSource").textContent, /行情通道 · Live（只读）/);
  let states = h.document.getElementById("ibCollectStates").textContent;
  assert.match(states, /只读连接：已就绪/);
  assert.match(states, /采集开关：未启用/);
  assert.match(states, /实际收数：未启用采集/);

  // Layer combo 2: Live ready, collection enabled, zero receipts -> explicitly distinguishes no actual reception yet!
  serverState = makeStatus({
    revision: "rev-s2",
    marketChannel: "live",
    channelGateways: { paper: "stopped", live: "ready" },
    production: { ib: true, reference_status: null },
  });
  await h.clock.advance(6000);
  states = h.document.getElementById("ibCollectStates").textContent;
  assert.match(states, /只读连接：已就绪/);
  assert.match(states, /采集开关：已启用/);
  assert.match(states, /实际收数：尚未收到有效回执/);

  // Layer combo 3: Live ready, collection enabled, real-time receipts observed
  serverState = makeStatus({
    revision: "rev-s3",
    marketChannel: "live",
    channelGateways: { paper: "stopped", live: "ready" },
    production: {
      ib: true,
      reference_status: {
        stale: false,
        generation: "g1",
        gaps: 2,
        counts: { requested: 87, confirmed: 85, realtime: 85, realtime_futures: 80, realtime_indexes: 5 },
      },
    },
  });
  await h.clock.advance(6000);
  states = h.document.getElementById("ibCollectStates").textContent;
  assert.match(states, /只读连接：已就绪/);
  assert.match(states, /采集开关：已启用/);
  assert.match(states, /实际收数：实时已收数（实时 85 条，期货 80，指数 5）/);
}

await testIndependentPaperLiveSwitchingBothDirections();
await testUnconfiguredChannelReasonAndSimulatedMode();
await testCancelFailureAndReadbackMismatchNeverMisreport();
await testBackgroundRefreshAndConflictCoordination();
await testCollectionPanelThreeLayerStatus();
console.log("PASS #307 independent IBKR reference market selector, isolation, conflict coordination, and 3-layer collection status");
