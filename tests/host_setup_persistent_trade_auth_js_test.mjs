// Offline regression tests for #308: Paper / Live independent persistent trade
// authorization switches, removal of fixed 1h/8h expiry UI, 3-column status display
// (authorization / execution / block reasons), idempotent enable/disable with
// non-cancellation/non-liquidation boundary notice, and #306/#307 compatibility.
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
    if (key === "id") return this.id || null;
    if (key === "name") return this.name || null;
    return this.attributes.has(key) ? this.attributes.get(key) : null;
  }

  removeAttribute(key) {
    this.attributes.delete(key);
  }

  append(...nodes) {
    for (const node of nodes) {
      if (typeof node === "string") {
        this.textContent += node;
      } else if (node) {
        node.parentNode = this;
        node.ownerDocument = this.ownerDocument;
        this.children.push(node);
      }
    }
  }

  add(option) {
    this.append(option);
  }

  replaceChildren(...nodes) {
    this.children = [];
    this.textContent = "";
    this.append(...nodes);
    if (this.tagName === "SELECT") {
      const sel = this.options.find((o) => o.defaultSelected) || this.options[0];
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

  scrollIntoView() {}

  showModal() {
    this.open = true;
  }

  close(val = "") {
    if (val) this.returnValue = val;
    this.open = false;
    if (typeof this.onclose === "function") this.onclose();
  }

  reset() {
    for (const el of this._formControls()) {
      if (el.type === "checkbox" || el.type === "radio") {
        el.checked = el.defaultChecked;
      } else if (el.tagName === "SELECT") {
        const def = el.options.find((o) => o.defaultSelected) || el.options[0];
        el.value = def ? def.value : "";
      } else if (el.type === "file") {
        el.value = "";
        el.files = [];
      } else {
        el.value = el.defaultValue;
      }
    }
  }

  _formControls() {
    if (this.tagName !== "FORM") return [];
    const found = [];
    const seen = new Set();
    const walk = (node) => {
      for (const child of node.children) {
        if (["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(child.tagName)) {
          seen.add(child);
          found.push(child);
        }
        walk(child);
      }
    };
    walk(this);
    if (this.ownerDocument && this.id) {
      for (const el of this.ownerDocument._allElements()) {
        if (!seen.has(el) && el.attributes.get("form") === this.id) {
          seen.add(el);
          found.push(el);
        }
      }
    }
    return found;
  }

  matches(selector) {
    selector = selector.trim();
    if (selector.startsWith("#")) return this.id === selector.slice(1);
    if (selector.startsWith("[") && selector.endsWith("]")) {
      const inner = selector.slice(1, -1);
      const eq = inner.indexOf("=");
      if (eq < 0) return this.attributes.has(inner);
      const k = inner.slice(0, eq).trim();
      const v = inner.slice(eq + 1).trim().replace(/^["']|["']$/g, "");
      if (k === "value") return this.value === v;
      if (k === "name") return this.name === v;
      return this.getAttribute(k) === v;
    }
    const notTypeBtn = selector.match(/^button:not\(\[type=button\]\)$/);
    if (notTypeBtn) return this.tagName === "BUTTON" && this.type !== "button";
    const tagAttr = selector.match(/^([a-z]+)\[([^=\]]+)=["']?([^"'\]]+)["']?\]$/i);
    if (tagAttr) {
      const [, tag, attr, val] = tagAttr;
      if (this.tagName !== tag.toUpperCase()) return false;
      if (attr === "type") return this.type === val;
      if (attr === "name") return this.name === val;
      return this.getAttribute(attr) === val;
    }
    if (selector === "details[open]") return this.tagName === "DETAILS" && this.open;
    return this.tagName === selector.toUpperCase();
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
    event.currentTarget = this;
    for (const fn of this._listeners.get(event.type) || []) fn(event);
    const prop = this["on" + event.type];
    if (typeof prop === "function") prop(event);
    if (event.bubbles && this.parentNode) {
      this.parentNode.dispatchEvent(event);
    } else if (event.bubbles && this.ownerDocument && this !== this.ownerDocument.root) {
      this.ownerDocument.dispatchEvent(event);
    }
  }
}

function createFormElementsProxy(form) {
  const list = () => form._formControls();
  const base = {};
  return new Proxy(base, {
    get(_target, prop) {
      if (prop === Symbol.iterator) return () => list()[Symbol.iterator]();
      if (prop === "length") return list().length;
      if (prop === "namedItem") {
        return (name) => list().find((el) => el.name === name || el.id === name) || null;
      }
      if (typeof prop === "string" && /^\d+$/.test(prop)) return list()[Number(prop)];
      const found = list().find((el) => el.name === prop || el.id === prop);
      if (found) return found;
      return undefined;
    },
  });
}

class FakeDocument {
  constructor(html) {
    this.root = new FakeElement("DOCUMENT", {}, this);
    this.activeElement = null;
    this.visibilityState = "visible";
    this._listeners = new Map();
    this._parseHtml(html);
  }

  _parseHtml(html) {
    const voidTags = new Set(["meta", "link", "input", "br", "hr", "img", "source"]);
    const stack = [this.root];
    const tokenRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9-]+)>|<([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g;
    let match;
    while ((match = tokenRe.exec(html)) !== null) {
      const [, closeTag, openTag, rawAttrs, textChunk] = match;
      if (closeTag) {
        for (let i = stack.length - 1; i > 0; i--) {
          if (stack[i].tagName === closeTag.toUpperCase()) {
            stack.length = i;
            break;
          }
        }
      } else if (openTag) {
        const tag = openTag.toLowerCase();
        if (tag === "doctype" || openTag.startsWith("!")) continue;
        const attrs = {};
        const attrRe = /([a-zA-Z0-9_:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
        let am;
        while ((am = attrRe.exec(rawAttrs || "")) !== null) {
          const [, k, dq, sq, bare] = am;
          attrs[k] = dq ?? sq ?? bare ?? true;
        }
        const el = new FakeElement(tag, attrs, this);
        stack[stack.length - 1].append(el);
        if (!voidTags.has(tag) && !rawAttrs.trim().endsWith("/")) {
          stack.push(el);
        }
      } else if (textChunk && stack.length > 1) {
        const parent = stack[stack.length - 1];
        if (!["SCRIPT", "STYLE"].includes(parent.tagName)) {
          parent.textContent += textChunk;
        }
      }
    }
    for (const sel of this.querySelectorAll("select")) {
      const def = sel.options.find((o) => o.defaultSelected) || sel.options[0];
      sel.value = def ? def.value : "";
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
    return this._allElements().filter((el) => el.tagName === "FORM");
  }

  getElementById(id) {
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

  dispatchEvent(event) {
    for (const fn of this._listeners.get(event.type) || []) fn(event);
  }
}

class FakeFormData {
  constructor(form) {
    this._entries = [];
    for (const el of form._formControls()) {
      if (!el.name || el.disabled) continue;
      if (el.type === "checkbox" || el.type === "radio") {
        if (el.checked) this._entries.push([el.name, el.value || "on"]);
      } else if (el.type === "file") {
        this._entries.push([el.name, el.files[0] || null]);
      } else if (el.type !== "button" && el.type !== "submit") {
        this._entries.push([el.name, el.value]);
      }
    }
  }
  get(key) {
    const entry = this._entries.find(([k]) => k === key);
    return entry ? entry[1] : null;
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

function makeChannel(port, overrides = {}) {
  return {
    armed: false,
    configured: true,
    probed: false,
    simulated: false,
    entities: [
      {
        id: port === 4002 ? "entity_paper" : "entity_live",
        enabled: false,
        children: [
          {
            id: "alpha",
            plan: "strat_a",
            version: "1.0.0",
            digest: "a".repeat(64),
            bindingRevision: 1,
            capital: "10000",
            risk: "risk_default",
            mode: "signal_only",
            enabled: false,
            switch: "steady",
          },
        ],
      },
    ],
    onboarding: { state: "ready", alias: port === 4002 ? "entity_paper" : "entity_live" },
    worker: { mode: "watch", reason: "", route: { accountId: port === 4002 ? "entity_paper" : "entity_live", contracts: { "SYN.XNYS": 37 } } },
    marketReadOnlyPort: port,
    executionPort: port + 1,
    subAccountCount: 1,
    activeFences: 0,
    quarantinedSymbols: 0,
    liveGrantMinutes: null,
    probeTargetAccountId: null,
    targetAccountId: null,
    authorizationEnabled: false,
    authorizationMode: "off",
    authorizationAccountId: null,
    authorizationUpdatedAt: null,
    authorizationUpdatedNs: null,
    legacyTemporaryDetected: false,
    executionState: "watching",
    executing: false,
    blockReasons: ["authorization_disabled"],
    ...overrides,
  };
}

function makeStatus(overrides = {}) {
  return {
    revision: "rev-1",
    ibkr: true,
    theta: false,
    databento: false,
    drive: false,
    library: false,
    smtp: false,
    mail: null,
    researchV4: null,
    production: null,
    mode: "paper",
    legacyMode: null,
    marketChannel: "paper",
    manualSync: false,
    source: "ib",
    ibFeedRetired: true,
    localFeed: false,
    baseSource: "ib",
    gateway: "ready",
    channelGateways: { paper: "ready", live: "ready", ...(overrides.channelGateways || {}) },
    summary: null,
    signals: false,
    following: false,
    orders: false,
    liveMinutes: null,
    auto: false,
    sdk: true,
    selected: false,
    probed: false,
    failure: "",
    channels: {
      paper: makeChannel(4002, overrides.channels?.paper),
      live: makeChannel(4001, overrides.channels?.live),
    },
    ...overrides,
    ...(overrides.channels
      ? {
          channels: {
            paper: makeChannel(4002, overrides.channels.paper),
            live: makeChannel(4001, overrides.channels.live),
          },
        }
      : {}),
    ...(overrides.channelGateways
      ? { channelGateways: { paper: "ready", live: "ready", ...overrides.channelGateways } }
      : {}),
  };
}

function createHarness({ fetchImpl, confirmImpl = () => true, viaWeb = false }) {
  const document = new FakeDocument(setupHtml);
  const confirms = [];
  const intervals = [];
  const sandbox = {
    console,
    Date,
    Math,
    Number,
    String,
    Boolean,
    Array,
    Object,
    Map,
    Set,
    Promise,
    Error,
    RegExp,
    JSON,
    Intl,
    AbortController,
    AbortSignal,
    Uint32Array,
    crypto: globalThis.crypto,
    document,
    FormData: FakeFormData,
    Option: function Option(text, value = text) {
      const opt = new FakeElement("option", { value }, document);
      opt.textContent = text;
      return opt;
    },
    location: {
      pathname: viaWeb ? "/manage/production/" : "/",
      hash: "#channels",
      replace() {},
      reload() {},
    },
    sessionStorage: {
      getItem: () => null,
      setItem() {},
      removeItem() {},
    },
    confirm: (msg) => {
      confirms.push(msg);
      return confirmImpl(msg);
    },
    fetch: fetchImpl,
    setTimeout: (fn) => {
      void fn;
      return 1;
    },
    clearTimeout() {},
    setInterval: (fn, ms) => {
      intervals.push({ fn, ms });
      return intervals.length;
    },
    clearInterval() {},
    window: null,
    globalThis: null,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  sandbox.window.addEventListener = () => {};
  vm.createContext(sandbox);
  vm.runInContext(setupJs, sandbox, { filename: "setup.js" });
  vm.runInContext(researchJs, sandbox, { filename: "research.js" });

  async function flush() {
    for (let i = 0; i < 12; i++) await Promise.resolve();
  }

  return { document, sandbox, confirms, intervals, flush };
}

function makeResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => "3600" },
    async json() {
      return body;
    },
  };
}

// Test 1: No fixed 1h/8h expiry input or wording; Paper & Live 3-column independent status display.
{
  assert.ok(!setupHtml.includes("Live 许可一小时有效"), "index.html must remove 1h expiry wording");
  assert.ok(!setupHtml.includes("duration_seconds"), "index.html must have no duration_seconds input");
  assert.ok(!setupJs.includes("确认授予 Live 一小时本机许可"), "setup.js must remove 1h grant confirm");
  assert.ok(setupHtml.includes("开启交易授权"), "index.html must have 开启交易授权 button");
  assert.ok(setupHtml.includes("关闭交易授权"), "index.html must have 关闭交易授权 button");
  assert.ok(
    setupHtml.includes("关闭交易授权会立即阻止新增委托，不会自动撤单或平仓，请单独核对已有挂单与持仓"),
    "index.html must display exact non-cancel/non-liquidation boundary notice"
  );

  const initialStatus = makeStatus({
    channels: {
      paper: {
        armed: true,
        executing: true,
        executionState: "executing",
        authorizationEnabled: true,
        authorizationMode: "persistent",
        authorizationAccountId: "entity_paper",
        targetAccountId: "entity_paper",
        blockReasons: [],
        worker: { mode: "execute", reason: "", route: { accountId: "entity_paper", contracts: { "SYN.XNYS": 37 } } },
      },
      live: {
        armed: false,
        executing: false,
        executionState: "blocked",
        authorizationEnabled: true,
        authorizationMode: "persistent",
        authorizationAccountId: "entity_live",
        blockReasons: ["pending_orders_detected", "account_identity_changed"],
      },
    },
  });

  const h = createHarness({
    fetchImpl: async (_url, opts) => {
      const req = JSON.parse(opts.body);
      if (req.action === "login") return makeResponse({ session: "sess-1", status: initialStatus });
      return makeResponse({ status: initialStatus });
    },
  });

  const authForm = h.document.getElementById("auth");
  authForm.elements.namedItem("key").value = "synthetic-admin-key";
  authForm.dispatchEvent({ type: "submit", preventDefault() {}, bubbles: true });
  await h.flush();

  // Paper column: persistent enabled + executing + no block
  assert.match(h.document.getElementById("paperAuthState").textContent, /已开启（持久，无固定到期）/);
  assert.match(h.document.getElementById("paperAuthState").textContent, /entity_paper/);
  assert.equal(h.document.getElementById("paperExecState").textContent, "执行中");
  assert.equal(h.document.getElementById("paperBlockReasons").textContent, "无阻断");

  // Live column: persistent enabled + blocked + explicit Chinese block reasons!
  assert.match(h.document.getElementById("liveAuthState").textContent, /已开启（持久，无固定到期）/);
  assert.match(h.document.getElementById("liveAuthState").textContent, /entity_live/);
  assert.match(h.document.getElementById("liveExecState").textContent, /已阻断/);
  const liveReasons = h.document.getElementById("liveBlockReasons").textContent;
  assert.match(liveReasons, /未决订单/);
  assert.match(liveReasons, /账号已变更/);

  // Active order alert has NO countdown minutes
  assert.ok(!h.document.getElementById("orderAlert").textContent.includes("分钟"));
  assert.match(h.document.getElementById("orderAlert").textContent, /PAPER 持久交易授权已开启（执行中）/);
}

// Test 2: Idempotent enable & disable operations, confirmation dialogs with channel/alias/boundary,
// and legacy temporary detection display.
{
  const sent = [];
  let serverStatus = makeStatus({
    channels: {
      paper: {
        probed: true,
        probeTargetAccountId: "entity_paper",
      },
      live: {
        authorizationEnabled: false,
        authorizationMode: "off",
        legacyTemporaryDetected: true,
        executionState: "watching",
        executing: false,
        blockReasons: ["legacy_temporary_authorization_not_migrated", "authorization_disabled"],
      },
    },
  });

  const h = createHarness({
    fetchImpl: async (_url, opts) => {
      const req = JSON.parse(opts.body);
      sent.push(req);
      if (req.action === "login") return makeResponse({ session: "sess-2", status: serverStatus });
      if (req.action === "enable-channel-authorization") {
        const ch = req.args.channel;
        const already = serverStatus.channels[ch].authorizationEnabled;
        serverStatus = makeStatus({
          ...serverStatus,
          channels: {
            ...serverStatus.channels,
            [ch]: {
              ...serverStatus.channels[ch],
              armed: true,
              executing: true,
              executionState: "executing",
              authorizationEnabled: true,
              authorizationMode: "persistent",
              authorizationAccountId: req.args.target || `entity_${ch}`,
              targetAccountId: req.args.target || `entity_${ch}`,
              legacyTemporaryDetected: false,
              blockReasons: [],
              worker: { mode: "execute", reason: "", route: serverStatus.channels[ch].worker.route },
            },
          },
        });
        return makeResponse({
          status: serverStatus,
          channelAuthorization: { armed: true, authorized: true, idempotent: already },
        });
      }
      if (req.action === "disable-channel-authorization") {
        const ch = req.args.channel;
        serverStatus = makeStatus({
          ...serverStatus,
          channels: {
            ...serverStatus.channels,
            [ch]: {
              ...serverStatus.channels[ch],
              armed: false,
              executing: false,
              executionState: "watching",
              authorizationEnabled: false,
              authorizationMode: "off",
              targetAccountId: null,
              blockReasons: ["authorization_disabled"],
              worker: { mode: "watch", reason: "", route: serverStatus.channels[ch].worker.route },
            },
          },
        });
        return makeResponse({
          status: serverStatus,
          channelAuthorization: { armed: false, authorized: false, idempotent: false },
        });
      }
      if (req.action === "stop-new-orders") {
        return makeResponse({
          status: serverStatus,
          fence: { scope: req.args.scope, active: true, openOrders: 1, openPositions: 2 },
        });
      }
      return makeResponse({ status: serverStatus });
    },
  });

  const authForm = h.document.getElementById("auth");
  authForm.elements.namedItem("key").value = "synthetic-admin-key";
  authForm.dispatchEvent({ type: "submit", preventDefault() {}, bubbles: true });
  await h.flush();

  // Live shows legacy temporary grant NOT migrated
  assert.match(h.document.getElementById("liveAuthState").textContent, /未开启（检测到旧版临时许可，未自动升级）/);
  assert.match(h.document.getElementById("liveBlockReasons").textContent, /检测到旧版临时许可/);

  // Paper is selected: select entity_paper, fill grant form, submit enable twice (idempotent!)
  const targetSel = h.document.getElementById("channelTarget");
  targetSel.value = "entity_paper";
  targetSel.dispatchEvent({ type: "change", bubbles: true });
  const grantForm = h.document.getElementById("channelGrant");
  grantForm.elements.namedItem("account").value = "DU123456";
  grantForm.elements.namedItem("confirm").value = "PAPER";
  grantForm.elements.namedItem("key").value = "synthetic-admin-key";
  assert.equal(h.document.getElementById("channelArm").disabled, false);

  // Verify #306 form preservation: background poll must NOT wipe typed fields in #channelGrant!
  grantForm.elements.namedItem("account").dispatchEvent({ type: "input", bubbles: true });
  await h.intervals[0].fn();
  await h.flush();
  assert.equal(grantForm.elements.namedItem("account").value, "DU123456", "#306 dirty input in channelGrant preserved");

  // Enable Paper trade authorization
  grantForm.dispatchEvent({ type: "submit", preventDefault() {}, bubbles: true });
  await h.flush();
  const enableReq = sent.find((r) => r.action === "enable-channel-authorization");
  assert.ok(enableReq, "must call enable-channel-authorization");
  assert.equal(enableReq.args.channel, "paper");
  assert.ok(!("duration_seconds" in enableReq.args), "must never send duration_seconds");
  assert.match(h.confirms.at(-1), /Paper/);
  assert.match(h.confirms.at(-1), /entity_paper/);
  assert.match(h.confirms.at(-1), /无固定到期时间/);

  // Idempotent 2nd enable: button stays enabled for same already-authorized target!
  assert.equal(h.document.getElementById("channelArm").disabled, false);
  grantForm.elements.namedItem("account").value = "DU123456";
  grantForm.elements.namedItem("confirm").value = "PAPER";
  grantForm.elements.namedItem("key").value = "synthetic-admin-key";
  grantForm.dispatchEvent({ type: "submit", preventDefault() {}, bubbles: true });
  await h.flush();
  assert.match(h.document.getElementById("message").textContent, /幂等确认/);

  // Live remains untouched (OFF) while Paper was enabled
  assert.match(h.document.getElementById("liveAuthState").textContent, /未开启/);
  assert.match(h.document.getElementById("paperAuthState").textContent, /已开启（持久，无固定到期）/);

  // Disable Paper -> confirm must show channel, entity alias, and exact non-cancel/non-liquidation boundary!
  h.document.getElementById("channelStop").onclick();
  await h.flush();
  const disableReq = sent.find((r) => r.action === "disable-channel-authorization");
  assert.ok(disableReq, "must call disable-channel-authorization");
  assert.equal(disableReq.args.channel, "paper");
  assert.match(
    h.confirms.at(-1),
    /关闭交易授权会立即阻止新增委托，不会自动撤单或平仓，请单独核对已有挂单与持仓/
  );
  assert.match(h.confirms.at(-1), /entity_paper/);
  assert.equal(h.document.getElementById("paperAuthState").textContent, "未开启");
  assert.equal(h.document.getElementById("paperExecState").textContent, "仅观察（未授权执行）");
  assert.match(h.document.getElementById("message").textContent, /不会自动撤单或平仓/);

  // Emergency stop fence also reinforces non-cancel/non-liquidation boundary
  const fenceForm = h.document.getElementById("stopFence");
  fenceForm.dispatchEvent({ type: "submit", preventDefault() {}, bubbles: true });
  await h.flush();
  assert.match(
    h.confirms.at(-1),
    /不会自动撤单或平仓，请单独核对已有挂单与持仓/
  );
  assert.match(
    h.document.getElementById("fenceReport").textContent,
    /未结委托 1 笔，剩余持仓 2 项。不会自动撤单或平仓/
  );

  // #307 reference market selector stays completely independent of trade authorization
  assert.equal(h.document.getElementById("marketChannel").textContent.includes("Paper"), true);
}

console.log("PASS #308 persistent trade authorization UI, 3-column status, idempotent controls, boundary notice, and #306/#307 compatibility");
