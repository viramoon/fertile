// Standalone Node.js DOM & CSS regression suite for #309:
// - Clarified headings & section separation: 历史回补进度（自动）, 查询本机数据缺口（只读）, 存储与主盘同步
// - Fixed 3-source order (Databento -> IBKR -> ThetaData), 4-layer state separation, pinpoint next-step guidance
//   (saved credential + disabled collection jumps directly to asset collection panel, never tells user to reconfigure credentials)
// - 5 lifecycle states rendered: unconfigured, saved-disabled, running (shards/batches + explicit timezone), waiting (reason), error
//   and never falsely reporting uncollected/disabled/unverified states as no-gap
// - Unified saved credential copy & .state.ok CSS class between Databento and ThetaData in 连接与凭据
// - Smart default last completed US trading day (weekend, intraday, pre-market, holiday, after-close)
// - Three-state read-only gap query results (本机无记录 / 远端尚未核验 / 确认缺口), read-only preservation across 6s polls & focus
// - Desktop grid alignment, side-by-side date inputs, spaced buttons, and @media narrow mobile single-column zero horizontal overflow CSS
// - Storage section 32 GiB (and adjustable) reclaimable disk cache budget & per-source main-disk sync / backup status

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import vm from "node:vm";

const repoRoot = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const indexHtml = readFileSync(path.join(repoRoot, "deploy/setup/index.html"), "utf8");
const setupCss = readFileSync(path.join(repoRoot, "deploy/setup/setup.css"), "utf8");
const setupJs = readFileSync(path.join(repoRoot, "deploy/setup/setup.js"), "utf8");

class FakeClassList {
  constructor(el) {
    this.el = el;
    this.set = new Set((el.attributes.class || "").split(/\s+/).filter(Boolean));
  }
  add(...names) {
    for (const n of names) if (n) this.set.add(n);
    this._sync();
  }
  remove(...names) {
    for (const n of names) this.set.delete(n);
    this._sync();
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) this.set.delete(name);
      else this.set.add(name);
    } else if (force) this.set.add(name);
    else this.set.delete(name);
    this._sync();
    return this.set.has(name);
  }
  contains(name) {
    return this.set.has(name);
  }
  _sync() {
    this.el.attributes.class = Array.from(this.set).join(" ");
  }
}

class FakeElement {
  constructor(tagName, attrs = {}, doc = null) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = doc;
    this.attributes = {};
    this._dataset = {};
    this.dataset = new Proxy(this._dataset, {
      set: (target, prop, value) => {
        target[prop] = String(value);
        const attr = "data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
        this.attributes[attr] = String(value);
        return true;
      },
      deleteProperty: (target, prop) => {
        delete target[prop];
        const attr = "data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
        delete this.attributes[attr];
        return true;
      },
    });
    this.children = [];
    this.parentNode = null;
    this._text = "";
    this.hidden = false;
    this.disabled = false;
    this.required = false;
    this.checked = false;
    this.defaultChecked = false;
    this._value = "";
    this.defaultValue = "";
    this.defaultSelected = false;
    this.files = [];
    this.open = false;
    this.scrolled = 0;
    this.listeners = new Map();
    for (const [k, v] of Object.entries(attrs)) {
      this.setAttribute(k, v);
    }
    this.classList = new FakeClassList(this);
  }
  get id() { return this.attributes.id || ""; }
  set id(v) { this.setAttribute("id", v); }
  get name() { return this.attributes.name || ""; }
  set name(v) { this.setAttribute("name", v); }
  get className() { return this.attributes.class || ""; }
  set className(v) {
    this.attributes.class = String(v ?? "");
    this.classList = new FakeClassList(this);
  }
  get type() {
    if (this.tagName === "INPUT") return (this.attributes.type || "text").toLowerCase();
    if (this.tagName === "BUTTON") return (this.attributes.type || "submit").toLowerCase();
    if (this.tagName === "SELECT") return "select-one";
    if (this.tagName === "TEXTAREA") return "textarea";
    return "";
  }
  set type(v) { this.setAttribute("type", v); }
  get form() {
    let p = this.parentNode;
    while (p) {
      if (p.tagName === "FORM") return p;
      p = p.parentNode;
    }
    if (this.attributes.form && this.ownerDocument) {
      return this.ownerDocument.getElementById(this.attributes.form);
    }
    return null;
  }
  get options() {
    if (this.tagName !== "SELECT") return [];
    return this.children.filter((c) => c.tagName === "OPTION");
  }
  get value() {
    if (this.tagName === "SELECT") {
      const opts = this.options;
      if (opts.some((o) => o.value === this._value)) return this._value;
      const sel = opts.find((o) => o.defaultSelected) || opts[0];
      return sel ? sel.value : this._value;
    }
    return this._value;
  }
  set value(v) { this._value = String(v ?? ""); }
  get textContent() {
    if (this.children.length) return this.children.map((c) => c.textContent).join("");
    return this._text;
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v ?? "");
  }
  setAttribute(k, v) {
    const val = v === true ? "" : String(v);
    this.attributes[k] = val;
    if (k === "hidden") this.hidden = true;
    else if (k === "disabled") this.disabled = true;
    else if (k === "required") this.required = true;
    else if (k === "checked") { this.checked = true; this.defaultChecked = true; }
    else if (k === "selected") this.defaultSelected = true;
    else if (k === "value") { this._value = val; this.defaultValue = val; }
    else if (k.startsWith("data-")) {
      const prop = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[prop] = val;
    }
  }
  getAttribute(k) { return Object.hasOwn(this.attributes, k) ? this.attributes[k] : null; }
  removeAttribute(k) {
    delete this.attributes[k];
    if (k === "hidden") this.hidden = false;
    else if (k === "disabled") this.disabled = false;
  }
  append(...nodes) {
    for (const node of nodes) {
      if (typeof node === "string") this._text += node;
      else if (node) {
        node.parentNode = this;
        this.children.push(node);
      }
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = "";
    this.append(...nodes);
  }
  add(opt) { this.append(opt); }
  remove() {
    if (this.parentNode) {
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    }
  }
  reset() {
    for (const el of this.elements || []) {
      if (el.type === "checkbox" || el.type === "radio") el.checked = el.defaultChecked;
      else if (el.tagName === "SELECT") {
        const def = el.options.find((o) => o.defaultSelected) || el.options[0];
        el.value = def ? def.value : "";
      } else if (el.type === "file") {
        el.files = [];
        el.value = "";
      } else {
        el.value = el.defaultValue;
      }
    }
  }
  focus() { if (this.ownerDocument) this.ownerDocument.activeElement = this; }
  scrollIntoView() { this.scrolled += 1; }
  showModal() { this.open = true; }
  close(v) { this.open = false; if (v !== undefined) this.returnValue = v; this.onclose?.(); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(ev) {
    const event = { target: this, currentTarget: this, bubbles: true, preventDefault() {}, ...ev };
    if (event.type === "click" && typeof this.onclick === "function") this.onclick(event);
    if (event.type === "submit" && typeof this.onsubmit === "function") this.onsubmit(event);
    if (event.type === "change" && typeof this.onchange === "function") this.onchange(event);
    for (const fn of this.listeners.get(event.type) || []) fn(event);
    let cur = this.parentNode;
    while (cur && event.bubbles) {
      if (event.type === "change" && typeof cur.onchange === "function") cur.onchange(event);
      for (const fn of cur.listeners.get(event.type) || []) fn(event);
      cur = cur.parentNode;
    }
    if (event.bubbles && this.ownerDocument) {
      for (const fn of this.ownerDocument.listeners.get(event.type) || []) fn(event);
    }
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (matchesSimple(cur, sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(selector) {
    const parts = selector.split(",").map((s) => s.trim());
    const out = [];
    const walk = (node) => {
      for (const child of node.children) {
        if (parts.some((p) => matchesSimple(child, p))) out.push(child);
        walk(child);
      }
    };
    walk(this);
    return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  get elements() {
    if (this.tagName !== "FORM") return undefined;
    const controls = [];
    const walk = (node) => {
      for (const c of node.children) {
        if (["INPUT", "SELECT", "TEXTAREA", "BUTTON"].includes(c.tagName)) controls.push(c);
        walk(c);
      }
    };
    walk(this);
    controls.namedItem = (name) => controls.find((c) => c.name === name || c.id === name) || null;
    return controls;
  }
}

function matchesSimple(el, sel) {
  if (!el || !sel) return false;
  if (sel.startsWith("#")) return el.id === sel.slice(1);
  if (sel.startsWith(".")) return el.classList.contains(sel.slice(1));
  if (sel.startsWith("[") && sel.endsWith("]")) {
    const inner = sel.slice(1, -1);
    const [k, v] = inner.split("=");
    if (v === undefined) return Object.hasOwn(el.attributes, k) || (k === "open" && el.open);
    return el.attributes[k] === v.replace(/^["']|["']$/g, "");
  }
  if (sel === "button:not([type=button])") return el.tagName === "BUTTON" && el.type !== "button";
  const m = sel.match(/^([a-z0-9]+)\[([^=\]]+)=["']?([^"'\]]+)["']?\]$/i);
  if (m) return el.tagName === m[1].toUpperCase() && el.attributes[m[2]] === m[3];
  const m2 = sel.match(/^([a-z0-9]+)\[([^=\]]+)\]$/i);
  if (m2) return el.tagName === m2[1].toUpperCase() && (Object.hasOwn(el.attributes, m2[2]) || (m2[2] === "open" && el.open));
  return el.tagName === sel.toUpperCase();
}

const VOID_TAGS = new Set(["META", "LINK", "INPUT", "BR", "HR", "IMG"]);

function parseHtml(html) {
  const doc = {
    root: new FakeElement("DOCUMENT", {}, null),
    activeElement: null,
    visibilityState: "visible",
    listeners: new Map(),
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    },
    createElement(tag) { return new FakeElement(tag, {}, doc); },
    getElementById(id) {
      let found = null;
      const walk = (n) => {
        if (found) return;
        for (const c of n.children) {
          if (c.id === id) { found = c; return; }
          walk(c);
        }
      };
      walk(doc.root);
      return found;
    },
    querySelectorAll(sel) { return doc.root.querySelectorAll(sel); },
    querySelector(sel) { return doc.root.querySelector(sel); },
    get forms() { return doc.root.querySelectorAll("form"); },
  };
  doc.root.ownerDocument = doc;
  const stack = [doc.root];
  const tokenRe = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9]+)\s*>|<([a-zA-Z0-9]+)((?:\s+[^<>]*?)?)(\/?)>|([^<]+)/g;
  let match;
  while ((match = tokenRe.exec(html)) !== null) {
    if (match[0].startsWith("<!--") || match[0].startsWith("<!")) continue;
    if (match[1]) {
      const closing = match[1].toUpperCase();
      for (let i = stack.length - 1; i > 0; i--) {
        if (stack[i].tagName === closing) { stack.length = i; break; }
      }
    } else if (match[2]) {
      const tag = match[2].toUpperCase();
      const attrStr = match[3] || "";
      const selfClose = match[4] === "/" || VOID_TAGS.has(tag);
      const attrs = {};
      const attrRe = /([a-zA-Z0-9:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
      let am;
      while ((am = attrRe.exec(attrStr)) !== null) {
        attrs[am[1]] = am[2] ?? am[3] ?? am[4] ?? true;
      }
      const el = new FakeElement(tag, attrs, doc);
      stack[stack.length - 1].append(el);
      if (!selfClose) stack.push(el);
    } else if (match[5]) {
      const txt = match[5];
      if (txt.trim()) stack[stack.length - 1].append(txt);
    }
  }
  return doc;
}

class FakeFormData {
  constructor(form) {
    this.entriesList = [];
    for (const el of form.elements || []) {
      if (!el.name || el.disabled) continue;
      if ((el.type === "checkbox" || el.type === "radio") && !el.checked) continue;
      if (el.type === "file") this.entriesList.push([el.name, el.files[0] || null]);
      else this.entriesList.push([el.name, el.value]);
    }
  }
  get(k) { const hit = this.entriesList.find(([key]) => key === k); return hit ? hit[1] : null; }
  getAll(k) { return this.entriesList.filter(([key]) => key === k).map(([, v]) => v); }
  has(k) { return this.entriesList.some(([key]) => key === k); }
  [Symbol.iterator]() { return this.entriesList[Symbol.iterator](); }
}

function makeStatus(overrides = {}) {
  const baseProd = {
    databento: false,
    ib: false,
    theta: "off",
    ib_lines: 100,
    ib_reserve: 5,
    budget_gib: 32,
    remote: true,
    archive_ib: false,
    archive_theta: false,
    source_states: { databento: "unconfigured", ib: "unconfigured", theta: "unconfigured" },
    history: {
      databento: { reason: "unconfigured", completed: 0, pending: null, last_success: null },
      ibkr: { reason: "unconfigured", completed: 0, pending: null, last_success: null },
      thetadata: { reason: "unconfigured", completed: 0, pending: null, last_success: null },
    },
    storage_status: {
      encryption: "plaintext",
      history_path: "data/history",
      state: "not_uploaded",
      cache_budget_gib: 32,
      cache_budget_scope: "reclaimable_disk_cache",
      remote_bound: true,
      backup_bound: true,
      migration: { state: "idle" },
      sources: [
        { source: "databento", label: "Databento", collection_enabled: false, archive_enabled: false, sync_state: "collection_disabled", backup_state: "collection_disabled", archived: 0, detail: "未启用该来源采集，主盘同步与备份未运行（已有远端数据保留）" },
        { source: "ibkr", label: "IBKR", collection_enabled: false, archive_enabled: false, sync_state: "collection_disabled", backup_state: "collection_disabled", archived: 0, detail: "未启用该来源采集，主盘同步与备份未运行（已有远端数据保留）" },
        { source: "thetadata", label: "ThetaData", collection_enabled: false, archive_enabled: false, sync_state: "collection_disabled", backup_state: "collection_disabled", archived: 0, detail: "未启用该来源采集，主盘同步与备份未运行（已有远端数据保留）" },
      ],
    },
    default_query_window: {
      day: "2026-07-03",
      ny_date: "2026-07-04",
      ny_time: "11:00",
      timezone: "America/New_York",
      market_closed: true,
      reason_code: "weekend",
      reason: "当前为美股周末休市（美东 2026-07-04 11:00），默认起止日期已自动选择上一个已结束交易日 2026-07-03（America/New_York）。",
    },
    asset_sources: { option: "", indi: "", equity: "", futures: "" },
    ibkr_shared_budget: { total_lines: 100, user_reserve: 5, system_min_reserve: 5, effective_reserve: 5, shared_limit: 95, indi_used: 0, futures_used: 0, roll_overlap: 0, total_used: 0, remaining: 95, over_budget: false },
    equity_catalog: { active_count: 0, delisted_count: 0, pending_sync_count: 0, active_symbols: [], symbols: [] },
    market_intent: { mode: "idle", reason: "intent_pending", roots: { futures: [], indexes: [], focus: [] } },
  };
  const prod = { ...baseProd, ...(overrides.production || {}) };
  return {
    revision: overrides.revision || "rev-309-1",
    drive: overrides.drive ?? true,
    databento: overrides.databento ?? false,
    theta: overrides.theta ?? false,
    ibkr: overrides.ibkr ?? false,
    library: false,
    selected: false,
    manualSync: false,
    source: "replay",
    mode: null,
    legacyMode: null,
    gateway: "stopped",
    marketChannel: overrides.marketChannel ?? null,
    channelGateways: { paper: "stopped", live: "stopped" },
    orders: false,
    signals: false,
    auto: false,
    sdk: false,
    localFeed: false,
    ibFeedRetired: true,
    channels: overrides.channels || {
      paper: { configured: false, entities: [], marketReadOnlyPort: 4002, executionPort: 4003, subAccountCount: 0, activeFences: 0, quarantinedSymbols: 0 },
      live: { configured: false, entities: [], marketReadOnlyPort: 4001, executionPort: 4004, subAccountCount: 0, activeFences: 0, quarantinedSymbols: 0 },
    },
    production: prod,
  };
}

function createHarness(fetchImpl) {
  const doc = parseHtml(indexHtml);
  const intervals = [];
  const timeouts = new Map();
  let nextTimerId = 1;
  const sandbox = {
    document: doc,
    window: { addEventListener() {}, BroadcastChannel: null },
    location: { pathname: "/", hash: "", replace() {} },
    FormData: FakeFormData,
    Option: function (text, value = "") {
      const opt = doc.createElement("option");
      opt.textContent = text;
      opt.value = value;
      return opt;
    },
    AbortController,
    AbortSignal,
    Intl,
    Date,
    setTimeout(fn) {
      const id = nextTimerId++;
      timeouts.set(id, fn);
      return id;
    },
    clearTimeout(id) { timeouts.delete(id); },
    setInterval(fn, ms) { intervals.push({ fn, ms }); return intervals.length; },
    clearInterval() {},
    confirm: () => true,
    fetch: fetchImpl,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(setupJs, sandbox, { filename: "deploy/setup/setup.js" });
  return { doc, sandbox, intervals };
}

const flush = () => new Promise((r) => setTimeout(r, 15));

// ---------------------------------------------------------------------------
// 1. Headings, section separation, desktop grid & mobile responsive CSS rules
// ---------------------------------------------------------------------------
{
  const doc = parseHtml(indexHtml);
  assert.equal(doc.getElementById("historyStatus").querySelector("h2").textContent, "历史回补进度（自动）");
  assert.equal(doc.getElementById("gapQueryBlock").querySelector("h2").textContent, "查询本机数据缺口（只读）");
  assert.equal(doc.getElementById("storagePanel").querySelector("h2").textContent, "存储与主盘同步");
  assert.ok(doc.getElementById("historyStatus").classList.contains("collectionBlock"));
  assert.ok(doc.getElementById("gapQueryBlock").classList.contains("collectionBlock"));
  assert.ok(doc.getElementById("storagePanel").id === "storagePanel");
  assert.notEqual(doc.getElementById("historyStatus"), doc.getElementById("storagePanel"));
  assert.notEqual(doc.getElementById("gapQueryBlock"), doc.getElementById("storagePanel"));

  // Desktop grid & side-by-side dates & spaced primary/secondary buttons
  assert.match(setupCss, /\.collectionBlock\{[^}]*padding:30px 34px/);
  assert.match(setupCss, /\.sourceRow\{[^}]*display:grid;grid-template-columns:/);
  assert.match(setupCss, /\.gapFieldGroup\{[^}]*display:grid;grid-template-columns:minmax\(0,1fr\) minmax\(0,1\.35fr\) minmax\(0,1fr\)/);
  assert.match(setupCss, /\.gapDateRow\{[^}]*display:grid;grid-template-columns:repeat\(2,minmax\(0,1fr\)\)/);
  assert.match(setupCss, /\.gapActions\{[^}]*gap:14px/);

  // Narrow / mobile single-column & zero horizontal overflow rules
  const mediaMatch = setupCss.match(/@media\(max-width:720px\)\{([\s\S]*)\}\s*$/);
  assert.ok(mediaMatch, "must contain @media(max-width:720px) responsive block");
  const mobileCss = mediaMatch[1];
  assert.match(mobileCss, /overflow-x:clip/);
  assert.match(mobileCss, /\.sourceRow\.sourceHeader\{display:none\}/);
  assert.match(mobileCss, /\.sourceRow:not\(\.sourceHeader\)\{grid-template-columns:1fr/);
  assert.match(mobileCss, /\.cellLabel\{display:block\}/);
  assert.match(mobileCss, /\.gapFieldGroup,\.gapDateRow\{grid-template-columns:1fr/);

  // Check DOM grouping inside #marketQuery
  const mq = doc.getElementById("marketQuery");
  const fieldGroup = mq.querySelector(".gapFieldGroup");
  const dateRow = mq.querySelector(".gapDateRow");
  const actionsRow = mq.querySelector(".gapActions");
  assert.ok(fieldGroup.querySelector('input[name="symbol"]'));
  assert.ok(fieldGroup.querySelector('select[name="asset"]'));
  assert.ok(fieldGroup.querySelector('select[name="use"]'));
  assert.ok(dateRow.querySelector('input[name="start"]'));
  assert.ok(dateRow.querySelector('input[name="end"]'));
  assert.equal(actionsRow.querySelector("#marketQuerySubmit").textContent, "查询缺口");
  assert.equal(actionsRow.querySelector("#marketQueryReset").textContent, "清空 / 重置");
}

// ---------------------------------------------------------------------------
// 2. Unified Databento & ThetaData saved badge copy, .state.ok class, & save toast
// ---------------------------------------------------------------------------
{
  let currentStatus = makeStatus({ databento: false, theta: false });
  const h = createHarness(async (_url, opts) => {
    const body = JSON.parse(opts.body);
    if (body.action === "login") return { ok: true, status: 200, json: async () => ({ session: "tok-1", expiresIn: 3600, status: currentStatus }) };
    if (body.action === "databento") {
      currentStatus = makeStatus({ ...currentStatus, revision: "rev-2", databento: true });
      return { ok: true, status: 200, json: async () => ({ status: currentStatus }) };
    }
    if (body.action === "theta") {
      currentStatus = makeStatus({ ...currentStatus, revision: "rev-3", databento: true, theta: true });
      return { ok: true, status: 200, json: async () => ({ status: currentStatus }) };
    }
    return { ok: true, status: 200, json: async () => ({ status: currentStatus }) };
  });

  // Log in
  h.doc.getElementById("auth").elements.namedItem("key").value = "admin-key";
  h.doc.getElementById("auth").dispatchEvent({ type: "submit" });
  await flush();

  const eqBadge = h.doc.getElementById("eqKey");
  const thetaBadge = h.doc.getElementById("theta");
  assert.equal(eqBadge.textContent, "未配置");
  assert.equal(thetaBadge.textContent, "未配置");
  assert.equal(eqBadge.className, thetaBadge.className);
  assert.equal(eqBadge.classList.contains("ok"), false);

  // Save Databento key
  h.doc.getElementById("eqForm").elements.namedItem("key").value = "db-test-12345678";
  h.doc.getElementById("eqForm").dispatchEvent({ type: "submit" });
  await flush();
  const dbToast = h.doc.getElementById("message").textContent;
  assert.equal(eqBadge.textContent, "凭据已保存");
  assert.equal(eqBadge.classList.contains("ok"), true);

  // Save ThetaData key
  h.doc.getElementById("thetaForm").elements.namedItem("key").value = "theta-test-12345678";
  h.doc.getElementById("thetaForm").dispatchEvent({ type: "submit" });
  await flush();
  const thetaToast = h.doc.getElementById("message").textContent;
  assert.equal(thetaBadge.textContent, "凭据已保存");
  assert.equal(thetaBadge.classList.contains("ok"), true);

  // Identical copy, className, and save success toast!
  assert.equal(eqBadge.textContent, thetaBadge.textContent);
  assert.equal(eqBadge.className, thetaBadge.className);
  assert.equal(dbToast, thetaToast);
}

// ---------------------------------------------------------------------------
// 3. Fixed 3-source order, 4-layer states, 5 lifecycle scenarios, pinpoint guidance
// ---------------------------------------------------------------------------
{
  const h = createHarness(async () => ({ ok: true, status: 200, json: async () => ({}) }));

  // Scenario A: All 3 credentials saved, collection OFF (the exact v1.1.1 feedback scenario!)
  const savedOff = makeStatus({ databento: true, ibkr: true, theta: true });
  h.sandbox.render(savedOff);
  const rowsA = h.doc.getElementById("historySources").querySelectorAll(".sourceRow");
  assert.equal(rowsA.length, 3);
  assert.deepEqual(rowsA.map((r) => r.dataset.source), ["databento", "ibkr", "thetadata"]);
  assert.deepEqual(rowsA.map((r) => r.querySelector(".sourceName").textContent), ["Databento", "IBKR", "ThetaData"]);

  for (const row of rowsA) {
    const cells = row.querySelectorAll(".sourceCell");
    assert.equal(cells.length, 6);
    assert.equal(cells[1].querySelector(".state").textContent, "凭据已保存");
    assert.equal(cells[1].querySelector(".state").classList.contains("ok"), true);
    assert.equal(cells[2].querySelector(".state").textContent, "已关闭");
    assert.equal(cells[3].querySelector(".state").textContent, "未启动");
    const progText = cells[4].textContent;
    assert.match(progText, /采集已关闭/);
    assert.match(progText, /不代表无缺口/);
    assert.doesNotMatch(progText, /已完成 0 · 最近成功 暂无记录/);
    // Guidance MUST point to collection setup, NEVER to credential reconfiguration!
    const guideBtn = cells[5].querySelector("button");
    assert.equal(guideBtn.dataset.action, "open-collect");
    assert.match(guideBtn.textContent, /前往 .*采集设置/);
    assert.doesNotMatch(cells[5].textContent, /连接与凭据/);
  }
  // Clicking Databento's guidance button scrolls to #assetPanelEquity and focuses #assetSourceEquity
  rowsA[0].querySelector('button[data-action="open-collect"]').dispatchEvent({ type: "click" });
  assert.equal(h.doc.getElementById("assetPanelEquity").scrolled, 1);
  assert.equal(h.doc.activeElement, h.doc.getElementById("assetSourceEquity"));

  // Scenario B: Unconfigured (missing credentials) -> identifies exact missing credential & jumps to credentials/channels
  const unconf = makeStatus({ databento: false, ibkr: false, theta: false });
  h.sandbox.render(unconf);
  const rowsB = h.doc.getElementById("historySources").querySelectorAll(".sourceRow");
  assert.match(rowsB[0].textContent, /缺少.*Databento API Key/);
  assert.match(rowsB[1].textContent, /缺少.*IBKR/);
  assert.match(rowsB[2].textContent, /缺少.*ThetaData API Key/);
  for (const row of rowsB) {
    assert.match(row.querySelector(".sourceProgress").textContent, /未采集.*不代表无缺口/);
    assert.equal(row.querySelector("button").dataset.action, "open-credentials");
  }

  // Scenario C: Mixed running (with shards/batches + UTC timezone), waiting (with reason), error (with reason)
  const mixed = makeStatus({
    databento: true,
    ibkr: true,
    theta: true,
    production: {
      databento: true,
      ib: true,
      theta: "pro",
      source_states: { databento: "running", ib: "waiting", theta: "attention" },
      history: {
        databento: { reason: "ready", completed: 12, pending: 4, last_success: 1751558700 },
        ibkr: { reason: "realtime", completed: 5, pending: 3, last_success: "2025-07-03T15:30:00Z" },
        thetadata: { reason: "payment_required", completed: 2, pending: 8, last_success: null },
      },
    },
  });
  h.sandbox.render(mixed);
  const rowsC = h.doc.getElementById("historySources").querySelectorAll(".sourceRow");
  assert.deepEqual(rowsC.map((r) => r.dataset.source), ["databento", "ibkr", "thetadata"]);

  // Databento: running, 12 / 16 items, explicit UTC timezone, no shard/batch jargon
  const dbCells = rowsC[0].querySelectorAll(".sourceCell");
  assert.equal(dbCells[3].querySelector(".state").textContent, "运行中");
  assert.equal(dbCells[3].querySelector(".state").classList.contains("ok"), true);
  assert.match(dbCells[4].textContent, /已完成 12 \/ 共 16（待处理 4）/);
  assert.doesNotMatch(dbCells[4].textContent, /分片|请求批次/);
  assert.match(dbCells[4].textContent, /2025-07-03 16:05:00 UTC/);

  // IBKR: waiting with explicit wait reason + preserved progress notice + UTC timezone
  const ibCells = rowsC[1].querySelectorAll(".sourceCell");
  assert.equal(ibCells[3].querySelector(".state").textContent, "等待");
  assert.equal(ibCells[3].querySelector(".state").classList.contains("warn"), true);
  assert.match(ibCells[4].textContent, /等待原因：实时采集优先/);
  assert.match(ibCells[4].textContent, /已保留进度，条件恢复后自动继续/);
  assert.match(ibCells[4].textContent, /已完成 5 \/ 共 8（待处理 3）/);
  assert.doesNotMatch(ibCells[4].textContent, /分片|请求批次/);
  assert.match(ibCells[4].textContent, /2025-07-03 15:30:00 UTC/);

  // ThetaData: error with explicit reason + counts
  const thCells = rowsC[2].querySelectorAll(".sourceCell");
  assert.equal(thCells[3].querySelector(".state").textContent, "异常（需检查）");
  assert.equal(thCells[3].querySelector(".state").classList.contains("bad"), true);
  assert.match(thCells[4].textContent, /异常：报价非零，已停止下载/);
  assert.match(thCells[4].textContent, /已完成 2 \/ 共 10（待处理 8）/);
  assert.doesNotMatch(thCells[4].textContent, /分片|请求批次/);
}

// ---------------------------------------------------------------------------
// 4. Smart default last completed US trading day (JS helper across market states)
// ---------------------------------------------------------------------------
{
  const h = createHarness(async () => ({ ok: true, status: 200, json: async () => ({}) }));
  // Saturday 2026-07-11 11:00 EDT (15:00 UTC) -> rolls back to Friday 2026-07-10
  const sat = h.sandbox.computeLastCompletedTradingDay(new Date("2026-07-11T15:00:00Z"));
  assert.equal(sat.day, "2026-07-10");
  assert.equal(sat.reason_code, "weekend");
  assert.equal(sat.market_closed, true);
  assert.match(sat.reason, /周末休市.*2026-07-10.*America\/New_York/);

  // Monday 2026-07-13 11:30 EDT (15:30 UTC) intraday before 16:00 close -> rolls back to Friday 2026-07-10
  const intraday = h.sandbox.computeLastCompletedTradingDay(new Date("2026-07-13T15:30:00Z"));
  assert.equal(intraday.day, "2026-07-10");
  assert.equal(intraday.reason_code, "intraday");
  assert.equal(intraday.market_closed, true);
  assert.match(intraday.reason, /盘中尚未收盘.*2026-07-10/);

  // Monday 2026-07-13 17:00 EDT (21:00 UTC) after close -> stays 2026-07-13
  const afterClose = h.sandbox.computeLastCompletedTradingDay(new Date("2026-07-13T21:00:00Z"));
  assert.equal(afterClose.day, "2026-07-13");
  assert.equal(afterClose.reason_code, "completed_today");
  assert.equal(afterClose.market_closed, false);

  // Independence Day observed Friday 2026-07-03 -> holiday rolls back to Thursday 2026-07-02
  const holiday = h.sandbox.computeLastCompletedTradingDay(new Date("2026-07-03T18:00:00Z"));
  assert.equal(holiday.day, "2026-07-02");
  assert.equal(holiday.reason_code, "holiday");
  assert.equal(holiday.market_closed, true);
  assert.match(holiday.reason, /休市日.*2026-07-02/);
}

// ---------------------------------------------------------------------------
// 5. Read-only gap query: 3-state results, default trading day, reset, and
//    preserving user inputs & focus across 6s background refreshes (#306 synergy)
// ---------------------------------------------------------------------------
{
  const requests = [];
  let rev = 1;
  const h = createHarness(async (_url, opts) => {
    const body = JSON.parse(opts.body);
    requests.push(body);
    if (body.action === "login") {
      return { ok: true, status: 200, json: async () => ({ session: "tok-gap", expiresIn: 3600, status: makeStatus({ revision: "rev-1", databento: true, theta: true }) }) };
    }
    if (body.action === "status") {
      rev += 1;
      return { ok: true, status: 200, json: async () => ({ status: makeStatus({ revision: "rev-" + rev, databento: true, theta: true }) }) };
    }
    if (body.action === "market-availability") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          availability: [
            { kind: "盘中分钟线", source: "Databento EQUS.MINI", credential: "Databento API Key", reason: "not_entitled", gap_state: "no_local_record", gap_label: "本机无记录", latest: null },
            { kind: "综合量日线", source: "Databento EQUS.SUMMARY", credential: "Databento API Key", reason: "observed", gap_state: "remote_unverified", gap_label: "远端尚未核验", latest: "2026-07-03" },
            { kind: "关联期权链", source: "ThetaData Options Pro", credential: "ThetaData API Key", reason: "missing", gap_state: "confirmed_gap", gap_label: "确认缺口", latest: "2026-07-02" },
          ],
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  });

  // Login -> default trading day populates start & end and note explains weekend market closed
  h.doc.getElementById("auth").elements.namedItem("key").value = "admin-key";
  h.doc.getElementById("auth").dispatchEvent({ type: "submit" });
  await flush();

  const mq = h.doc.getElementById("marketQuery");
  const symEl = mq.elements.namedItem("symbol");
  const assetEl = mq.elements.namedItem("asset");
  const useEl = mq.elements.namedItem("use");
  const startEl = mq.elements.namedItem("start");
  const endEl = mq.elements.namedItem("end");

  assert.equal(startEl.value, "2026-07-03");
  assert.equal(endEl.value, "2026-07-03");
  assert.match(h.doc.getElementById("marketDefaultDayNote").textContent, /周末休市.*2026-07-03/);

  // User edits query fields and focuses symbol input
  symEl.value = "NVDA";
  symEl.dispatchEvent({ type: "input" });
  assetEl.value = "option";
  assetEl.dispatchEvent({ type: "change" });
  useEl.value = "replay";
  useEl.dispatchEvent({ type: "change" });
  startEl.value = "2026-06-01";
  startEl.dispatchEvent({ type: "change" });
  endEl.value = "2026-06-30";
  endEl.dispatchEvent({ type: "change" });
  symEl.focus();

  // Trigger multiple 6s background refreshes with server revision changes
  for (let i = 0; i < 3; i++) {
    await h.intervals[0].fn();
    await flush();
  }
  assert.equal(symEl.value, "NVDA");
  assert.equal(assetEl.value, "option");
  assert.equal(useEl.value, "replay");
  assert.equal(startEl.value, "2026-06-01");
  assert.equal(endEl.value, "2026-06-30");
  assert.equal(h.doc.activeElement, symEl, "focus on #marketQuery must be preserved across 6s refreshes");
  assert.equal(h.doc.getElementById("conflictBanner").hidden, true, "read-only query form must never trigger config conflict banner");

  // Submit read-only gap query -> renders all 3 explicit gap states
  mq.dispatchEvent({ type: "submit" });
  await flush();
  const availReq = requests.find((r) => r.action === "market-availability");
  assert.deepEqual(availReq.args, { symbol: "NVDA", asset: "option", use: "replay", start: "2026-06-01", end: "2026-06-30" });
  assert.equal(requests.some((r) => r.action === "production"), false, "gap query must remain strictly read-only");

  const resultRows = h.doc.getElementById("marketResult").querySelectorAll(".gapResultRow");
  assert.equal(resultRows.length, 3);
  assert.equal(resultRows[0].dataset.gapState, "no_local_record");
  assert.equal(resultRows[0].querySelector(".state").textContent, "本机无记录");
  assert.match(resultRows[0].textContent, /无需重配凭据/);
  assert.match(resultRows[0].textContent, /不代表无缺口/);

  assert.equal(resultRows[1].dataset.gapState, "remote_unverified");
  assert.equal(resultRows[1].querySelector(".state").textContent, "远端尚未核验");
  assert.match(resultRows[1].textContent, /America\/New_York/);
  assert.match(resultRows[1].textContent, /尚未核验主盘全区间覆盖/);

  assert.equal(resultRows[2].dataset.gapState, "confirmed_gap");
  assert.equal(resultRows[2].querySelector(".state").textContent, "确认缺口");
  assert.match(resultRows[2].textContent, /存在数据缺失或不完整/);

  // Another 6s background refresh must NOT wipe the rendered query results!
  await h.intervals[0].fn();
  await flush();
  assert.equal(h.doc.getElementById("marketResult").querySelectorAll(".gapResultRow").length, 3);

  // Clicking Reset clears symbol/results and restores smart default completed trading day
  h.doc.getElementById("marketQueryReset").dispatchEvent({ type: "click" });
  assert.equal(symEl.value, "");
  assert.equal(assetEl.value, "equity");
  assert.equal(useEl.value, "history");
  assert.equal(startEl.value, "2026-07-03");
  assert.equal(endEl.value, "2026-07-03");
  assert.equal(h.doc.getElementById("marketResult").children.length, 0);
}

// ---------------------------------------------------------------------------
// 6. Storage section: 32 GiB reclaimable disk cache budget & per-source sync/backup
// ---------------------------------------------------------------------------
{
  const h = createHarness(async () => ({ ok: true, status: 200, json: async () => ({}) }));
  const st = makeStatus({
    drive: true,
    databento: true,
    ibkr: true,
    theta: true,
    production: {
      budget_gib: 32,
      databento: true,
      ib: true,
      archive_ib: false,
      theta: "off",
      storage_status: {
        encryption: "plaintext",
        history_path: "data/history",
        state: "recoverable",
        cache_budget_gib: 32,
        cache_budget_scope: "reclaimable_disk_cache",
        remote_bound: true,
        backup_bound: true,
        migration: { state: "idle" },
        sources: [
          { source: "databento", label: "Databento", collection_enabled: true, archive_enabled: true, sync_state: "verified", backup_state: "recoverable", archived: 14, detail: "已同步至 Drive 主盘与副本（已归档 14 个分区，可离线校验恢复）" },
          { source: "ibkr", label: "IBKR", collection_enabled: true, archive_enabled: false, sync_state: "archive_disabled", backup_state: "archive_disabled", archived: 0, detail: "已启用采集，但未开启 Drive 明文归档至主盘与副本" },
          { source: "thetadata", label: "ThetaData", collection_enabled: false, archive_enabled: false, sync_state: "collection_disabled", backup_state: "collection_disabled", archived: 0, detail: "未启用该来源采集，主盘同步与备份未运行（已有远端数据保留）" },
        ],
      },
    },
  });
  h.sandbox.render(st);

  const budgetBox = h.doc.getElementById("storageCacheBudgetSummary");
  assert.match(budgetBox.textContent, /32 GiB/);
  assert.match(budgetBox.textContent, /可回收/);

  // Adjusting budget_gib live updates the reclaimable cache budget explanation
  const budgetInput = h.doc.getElementById("collectForm").elements.namedItem("budget_gib");
  budgetInput.value = "64";
  budgetInput.dispatchEvent({ type: "input" });
  assert.match(budgetBox.textContent, /64 GiB/);

  // Per-source main-disk sync & backup rows in fixed Databento -> IBKR -> ThetaData order
  const syncRows = h.doc.getElementById("storageSourceSyncBody").querySelectorAll("tr");
  assert.equal(syncRows.length, 3);
  assert.deepEqual(syncRows.map((r) => r.dataset.source), ["databento", "ibkr", "thetadata"]);
  assert.match(syncRows[0].textContent, /Databento.*已校验.*可恢复.*14 个分区/);
  assert.match(syncRows[1].textContent, /IBKR.*未开启归档/);
  assert.match(syncRows[2].textContent, /ThetaData.*未启用采集/);
}

console.log("PASS #309 backfill progress, 3-source unified status, smart default trading day, 3-state gap query, responsive CSS, and storage sync UI");
