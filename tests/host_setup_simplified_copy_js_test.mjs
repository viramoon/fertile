// Regression test suite for #314: simplified setup UI copy across all deploy/setup
// tabs and dialogs across normal, blank, unauthorized, failed, expired, and legacy
// migration scenarios. Runs offline with synthetic fixtures only.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const REPO = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const setupHtml = fs.readFileSync(path.join(REPO, "deploy/setup/index.html"), "utf8");
const setupJs = fs.readFileSync(path.join(REPO, "deploy/setup/setup.js"), "utf8");
const researchJs = fs.readFileSync(path.join(REPO, "deploy/setup/research.js"), "utf8");
const setupCss = fs.readFileSync(path.join(REPO, "deploy/setup/setup.css"), "utf8");

class FakeClassList {
  constructor(el) {
    this.el = el;
    this.set = new Set();
  }
  _syncFromAttr(str) {
    this.set = new Set(String(str || "").split(/\s+/).filter(Boolean));
  }
  _syncToAttr() {
    this.el.attrs.class = Array.from(this.set).join(" ");
  }
  add(...names) {
    for (const n of names) if (n) this.set.add(n);
    this._syncToAttr();
  }
  remove(...names) {
    for (const n of names) this.set.delete(n);
    this._syncToAttr();
  }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) this.set.delete(name);
      else this.set.add(name);
    } else if (force) {
      this.set.add(name);
    } else {
      this.set.delete(name);
    }
    this._syncToAttr();
    return this.set.has(name);
  }
  contains(name) {
    return this.set.has(name);
  }
}

class FakeElement {
  constructor(tagName, ownerDocument) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = ownerDocument;
    this.attrs = Object.create(null);
    this.dataset = Object.create(null);
    this.children = [];
    this.parentNode = null;
    this.listeners = new Map();
    this.classList = new FakeClassList(this);
    this._textContent = "";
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
    this.returnValue = "";
  }
  get id() { return this.attrs.id || ""; }
  set id(v) { this.attrs.id = String(v); this.ownerDocument._indexId(this); }
  get name() { return this.attrs.name || ""; }
  set name(v) { this.attrs.name = String(v); }
  get type() {
    if (this.tagName === "INPUT") return (this.attrs.type || "text").toLowerCase();
    if (this.tagName === "BUTTON") return (this.attrs.type || "submit").toLowerCase();
    return "";
  }
  set type(v) { this.attrs.type = String(v ?? ""); }
  get className() { return this.attrs.class || ""; }
  set className(v) { this.attrs.class = String(v || ""); this.classList._syncFromAttr(this.attrs.class); }
  get value() {
    if (this.tagName === "SELECT") {
      if (this._value !== "") return this._value;
      const opt = this.options.find((o) => o.selected) || this.options[0];
      return opt ? opt.value : "";
    }
    return this._value;
  }
  set value(v) { this._value = String(v ?? ""); }
  get options() { return this.children.filter((c) => c.tagName === "OPTION"); }
  get textContent() {
    if (this.children.length) return this.children.map((c) => c.textContent).join("");
    return this._textContent;
  }
  set textContent(v) {
    this.children = [];
    this._textContent = String(v ?? "");
  }
  get form() {
    if (this.attrs.form) return this.ownerDocument.getElementById(this.attrs.form);
    let cur = this.parentNode;
    while (cur) {
      if (cur.tagName === "FORM") return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  get elements() {
    const controls = [];
    const walk = (node) => {
      for (const c of node.children) {
        if (["INPUT", "SELECT", "TEXTAREA", "BUTTON", "FIELDSET"].includes(c.tagName)) controls.push(c);
        walk(c);
      }
    };
    walk(this);
    if (this.tagName === "FORM" && this.id) {
      const seen = new Set(controls);
      this.ownerDocument._walk((n) => {
        if (n.attrs?.form === this.id && !seen.has(n)) controls.push(n);
      });
    }
    controls.namedItem = (name) => controls.find((c) => c.name === name || c.id === name) || null;
    return controls;
  }
  setAttribute(k, v) {
    const key = String(k).toLowerCase();
    const val = String(v ?? "");
    this.attrs[key] = val;
    if (key === "id") this.ownerDocument._indexId(this);
    if (key === "class") this.classList._syncFromAttr(val);
    if (key === "hidden") this.hidden = true;
    if (key === "disabled") this.disabled = true;
    if (key === "required") this.required = true;
    if (key === "checked") { this.checked = true; this.defaultChecked = true; }
    if (key === "selected") { this.selected = true; this.defaultSelected = true; }
    if (key === "value") { this._value = val; this.defaultValue = val; }
    if (key.startsWith("data-")) {
      const camel = key.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = val;
    }
  }
  getAttribute(k) {
    const key = String(k).toLowerCase();
    return Object.hasOwn(this.attrs, key) ? this.attrs[key] : null;
  }
  removeAttribute(k) {
    const key = String(k).toLowerCase();
    delete this.attrs[key];
    if (key === "hidden") this.hidden = false;
    if (key === "disabled") this.disabled = false;
  }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === "string") {
        const span = this.ownerDocument.createElement("span");
        span._textContent = n;
        span.parentNode = this;
        this.children.push(span);
      } else if (n) {
        n.parentNode = this;
        this.children.push(n);
      }
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._textContent = "";
    this.append(...nodes);
  }
  add(opt) { this.append(opt); }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  focus() { this.ownerDocument.activeElement = this; }
  scrollIntoView() {}
  showModal() { this.open = true; }
  close(val) {
    this.open = false;
    if (val !== undefined) this.returnValue = String(val);
    this.onclose?.();
  }
  reset() {
    for (const c of this.elements) {
      if (c.tagName === "INPUT") {
        if (c.type === "checkbox" || c.type === "radio") c.checked = c.defaultChecked;
        else if (c.type === "file") { c.files = []; c._value = ""; }
        else c._value = c.defaultValue;
      } else if (c.tagName === "SELECT") {
        const def = c.options.find((o) => o.defaultSelected) || c.options[0];
        c._value = def ? def.value : "";
      } else if (c.tagName === "TEXTAREA") {
        c._value = c.defaultValue;
      }
    }
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    ev.currentTarget = this;
    ev.preventDefault = ev.preventDefault || (() => { ev.defaultPrevented = true; });
    if (ev.type === "click" && typeof this.onclick === "function") this.onclick(ev);
    if (ev.type === "submit" && typeof this.onsubmit === "function") this.onsubmit(ev);
    if (ev.type === "change" && typeof this.onchange === "function") this.onchange(ev);
    for (const fn of this.listeners.get(ev.type) || []) fn(ev);
    if (this.parentNode && ev.type !== "submit") this.parentNode.dispatchEvent(ev);
    else if (ev.type !== "submit") this.ownerDocument._dispatchDocListeners(ev);
  }
  _matches(sel) {
    sel = sel.trim();
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel === "[data-tab]") return this.dataset.tab !== undefined;
    if (sel === "[value=keep]") return this._value === "keep";
    if (sel === "button:not([type=button])") return this.tagName === "BUTTON" && this.type !== "button";
    const m = sel.match(/^([a-z0-9]+)?(?:\[([a-z0-9_-]+)="?([^"\]]+)"?\])?$/i);
    if (m) {
      if (m[1] && this.tagName !== m[1].toUpperCase()) return false;
      if (m[2] && this.getAttribute(m[2]) !== m[3]) return false;
      return true;
    }
    return false;
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (cur._matches(sel)) return cur;
      cur = cur.parentNode;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const c of node.children) {
        if (c._matches(sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}

function parseHtml(html) {
  const doc = {
    body: null,
    activeElement: null,
    visibilityState: "visible",
    byId: new Map(),
    docListeners: new Map(),
    _indexId(el) { if (el.id) this.byId.set(el.id, el); },
    getElementById(id) { return this.byId.get(id) || null; },
    createElement(tag) { return new FakeElement(tag, this); },
    addEventListener(type, fn) {
      if (!this.docListeners.has(type)) this.docListeners.set(type, []);
      this.docListeners.get(type).push(fn);
    },
    _dispatchDocListeners(ev) {
      for (const fn of this.docListeners.get(ev.type) || []) fn(ev);
    },
    _walk(fn) {
      const walk = (node) => { fn(node); for (const c of node.children) walk(c); };
      walk(this.body);
    },
    get forms() {
      const out = [];
      this._walk((n) => { if (n.tagName === "FORM") out.push(n); });
      return out;
    },
    querySelectorAll(sel) { return this.body.querySelectorAll(sel); },
    querySelector(sel) { return this.body.querySelector(sel); },
  };
  doc.body = new FakeElement("body", doc);
  const voidTags = new Set(["meta", "link", "input", "br", "hr", "img"]);
  const stack = [doc.body];
  const tokenRe = /<!--[\s\S]*?-->|<\/([a-z0-9]+)>|<([a-z0-9]+)([^>]*?)(\/?)>|([^<]+)/gi;
  let m;
  while ((m = tokenRe.exec(html)) !== null) {
    if (m[1]) {
      const closeTag = m[1].toUpperCase();
      for (let i = stack.length - 1; i >= 1; i--) {
        if (stack[i].tagName === closeTag) { stack.length = i; break; }
      }
    } else if (m[2]) {
      const tag = m[2].toLowerCase();
      if (["!doctype", "html", "head", "title", "meta", "link", "script"].includes(tag)) continue;
      if (tag === "body") continue;
      const el = doc.createElement(tag);
      const attrStr = m[3] || "";
      const attrRe = /([a-z0-9:_-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/gi;
      let a;
      while ((a = attrRe.exec(attrStr)) !== null) {
        el.setAttribute(a[1], a[2] ?? a[3] ?? a[4] ?? "");
      }
      const parent = stack[stack.length - 1];
      el.parentNode = parent;
      parent.children.push(el);
      if (!m[4] && !voidTags.has(tag)) stack.push(el);
    } else if (m[5]) {
      const txt = m[5].replace(/&nbsp;/g, " ");
      if (txt.trim()) {
        const parent = stack[stack.length - 1];
        if (parent.children.length === 0) parent._textContent += txt;
        else {
          const span = doc.createElement("span");
          span._textContent = txt;
          span.parentNode = parent;
          parent.children.push(span);
        }
      }
    }
  }
  return doc;
}

class FakeFormData {
  constructor(form) {
    this.entries = [];
    for (const el of form.elements) {
      if (!el.name || el.disabled) continue;
      if (el.type === "checkbox") {
        if (el.checked) this.entries.push([el.name, el.value || "on"]);
      } else if (el.type === "radio") {
        if (el.checked) this.entries.push([el.name, el.value]);
      } else if (el.type === "file") {
        this.entries.push([el.name, el.files[0] || { name: "", size: 0, text: async () => "" }]);
      } else {
        this.entries.push([el.name, el.value]);
      }
    }
  }
  get(k) { const hit = this.entries.find(([key]) => key === k); return hit ? hit[1] : null; }
  getAll(k) { return this.entries.filter(([key]) => key === k).map(([, v]) => v); }
  has(k) { return this.entries.some(([key]) => key === k); }
  [Symbol.iterator]() { return this.entries[Symbol.iterator](); }
}

function createHarness(fetchImpl, { pathname = "/" } = {}) {
  const doc = parseHtml(setupHtml);
  const confirms = [];
  let confirmAnswer = true;
  const ctx = {
    document: doc,
    window: null,
    location: { pathname, hash: "", replace() {} },
    FormData: FakeFormData,
    Option: function Option(label, value = "") {
      const o = doc.createElement("option");
      o.textContent = label;
      o._value = String(value);
      return o;
    },
    AbortController,
    AbortSignal,
    URL,
    Blob,
    navigator: { clipboard: { writeText: async () => {} } },
    confirm: (msg) => { confirms.push(msg); return confirmAnswer; },
    fetch: fetchImpl,
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    Date,
    Intl,
    Math,
    JSON,
    console,
    crypto: globalThis.crypto,
  };
  ctx.window = ctx;
  ctx.globalThis = ctx;
  ctx.window.addEventListener = () => {};
  vm.createContext(ctx);
  vm.runInContext(setupJs, ctx, { filename: "deploy/setup/setup.js" });
  vm.runInContext(researchJs, ctx, { filename: "deploy/setup/research.js" });
  return {
    doc,
    ctx,
    confirms,
    setConfirm(val) { confirmAnswer = val; },
  };
}

function collectVisibleText(node, out = []) {
  if (!node || node.hidden) return out;
  if (node.tagName === "DETAILS" && !node.open) {
    // Only scan summary when details is collapsed
    const summary = node.children.find((c) => c.tagName === "SUMMARY");
    if (summary) collectVisibleText(summary, out);
    return out;
  }
  if (node.children.length === 0) {
    const t = String(node._textContent || "").trim();
    if (t) out.push(t);
  } else {
    for (const c of node.children) collectVisibleText(c, out);
  }
  return out;
}

function visibleTabTexts(doc) {
  const texts = [];
  for (const id of ["connections", "collection", "v4", "history", "channels", "strategy"]) {
    const sec = doc.getElementById(id);
    if (!sec) continue;
    const prevHidden = sec.hidden;
    sec.hidden = false;
    collectVisibleText(sec, texts);
    sec.hidden = prevHidden;
  }
  // Include top alerts, summary, and message toast
  for (const id of ["activeOrders", "conflictBanner", "message"]) {
    collectVisibleText(doc.getElementById(id), texts);
  }
  return texts.join("\n");
}

const FORBIDDEN_PATTERNS = [
  { name: "runtime.env path", re: /config\/runtime\.env|runtime\.env/i },
  { name: "private-subaccounts path", re: /private-subaccounts\//i },
  { name: "data/* internal path", re: /\bdata\/(history|macro|fundamentals|universe)\b/i },
  { name: "fertile/ internal path prefix", re: /\bfertile\/(config|data|backups|research|strategies)\//i },
  { name: "systemd service name", re: /fertile-host-setup\.service|web-notifier\.service/i },
  { name: "internal host ports", re: /\b(4001|4002|4003|4004|8083|8091)\b/ },
  { name: "internal protocol/version codename", re: /\bv1\.1\.1\b|正式研究调度\s*·\s*v4|fertile-v1-\*\.bin|fertile-rclone-migration\.v1|account-worker\.v1/i },
  { name: "research dir codenames", re: /\bresearch-(dev|in|out)\b|research\/(development|inbox|results|holdout)/i },
  { name: "raw OAuth scope strings", re: /\bdrive\.(file|readonly)\b|googleapis\.com\/auth/i },
  { name: "CLI commands in UI", re: /sudo\s+fertile|age-keygen\s+-y/i },
  { name: "raw backend field names", re: /\b(archive_theta|archive_ib|eq_start|eq_mini_end|cu_budget_limit|live_grant_deadline)\b/ },
  { name: "raw backend enum codes", re: /\b(missing_parent_risk_profile|reconciliation_or_quarantine_block|legacy_temporary_authorization_not_migrated|unmapped_internal_fault_code|unknown_provider_edge_case|setup_root_config_only|Trades=live|MBP-1=live)\b/ },
  { name: "raw stack trace", re: /Traceback \(most recent|TypeError:|\/home\/antigravity/i },
];

function assertNoTechnicalLeaks(text, scenarioName) {
  for (const { name, re } of FORBIDDEN_PATTERNS) {
    assert.doesNotMatch(
      text,
      re,
      `Scenario "${scenarioName}" leaked forbidden technical detail (${name}): matched ${re}`
    );
  }
}

function makeBaseStatus(overrides = {}) {
  return {
    revision: "rev-314-1",
    drive: true,
    databento: true,
    theta: true,
    ibkr: true,
    selected: false,
    sdk: true,
    manualSync: false,
    source: "replay",
    mode: "live",
    legacyMode: "live",
    gateway: "ready",
    signals: false,
    orders: false,
    localFeed: false,
    ibFeedRetired: false,
    marketChannel: "live",
    channelGateways: { paper: "ready", live: "ready" },
    channels: {
      paper: {
        configured: true,
        armed: false,
        executing: false,
        authorizationEnabled: false,
        executionState: "watching",
        blockReasons: ["authorization_disabled"],
        probed: false,
        simulated: false,
        entities: [],
        onboarding: { state: "ready", alias: "paper-alpha" },
        worker: { mode: "watch" },
        marketReadOnlyPort: 4002,
        executionPort: 4003,
        subAccountCount: 1,
        activeFences: 0,
        quarantinedSymbols: 0,
      },
      live: {
        configured: true,
        armed: false,
        executing: false,
        authorizationEnabled: false,
        executionState: "stopped",
        blockReasons: ["authorization_disabled"],
        probed: false,
        simulated: false,
        entities: [],
        onboarding: { state: "ready", alias: "live-main" },
        worker: { mode: "watch" },
        marketReadOnlyPort: 4001,
        executionPort: 4004,
        subAccountCount: 1,
        activeFences: 0,
        quarantinedSymbols: 0,
      },
    },
    production: {
      databento: true,
      ib: true,
      theta: "pro",
      budget_gib: 32,
      ib_lines: 100,
      ib_reserve: 5,
      ib_usage: 25,
      references_only: true,
      remote: true,
      source_states: { databento: "running", ib: "running", theta: "running" },
      history: {
        databento: { reason: "ready", completed: 10, pending: 2, last_success: "2026-07-03T16:00:00Z" },
        ibkr: { reason: "ready", completed: 8, pending: 0, last_success: "2026-07-03T16:00:00Z" },
        thetadata: { reason: "ready", completed: 6, pending: 1, last_success: "2026-07-03T16:00:00Z" },
      },
      storage_status: {
        encryption: "plaintext",
        state: "recoverable",
        sources: [
          { source: "databento", label: "Databento", sync_state: "verified", backup_state: "recoverable", detail: "已同步并校验" },
          { source: "ibkr", label: "IBKR", sync_state: "verified", backup_state: "recoverable", detail: "已同步并校验" },
          { source: "thetadata", label: "ThetaData", sync_state: "verified", backup_state: "recoverable", detail: "已同步并校验" },
        ],
      },
      market_intent: {
        mode: "active",
        reason: "ok",
        active: "gen-1",
        roots: { futures: ["ES"], indexes: ["SPX"], focus: ["SPY"] },
      },
      drive_layout: {
        layout_mode: "standard",
        directories: {
          config: { status: "present", entries: 3 },
          "data/history": { status: "present", entries: 12 },
          "data/universe": { status: "present", entries: 1 },
        },
        external_sources: [
          { source: "fed", category: "macro", status: "ok", paused: false, imported_count: 3, package_count: 5 },
        ],
        anomalies: [],
      },
      equity_catalog: {
        active_count: 2,
        delisted_count: 1,
        pending_sync_count: 0,
        active_symbols: ["AAPL", "SPY"],
        symbols: [
          { symbol: "AAPL", venue: "XNAS", asset: "equity", status: "active", effective_date: "2020-01-01", sync_state: "synced" },
        ],
      },
    },
    researchV4: {
      saved: true,
      enabled: false,
      effective: true,
      accepting: false,
      active: 0,
      unsettled: 0,
      verified: 1,
      blocked: 0,
      at: "2026-07-03 16:00:00 UTC",
      reasons: ["paused"],
      driveMapping: {
        development: "research/development",
        inbox: "research/inbox",
        results: "research/results",
        holdout: "research/holdout",
      },
      restrictedDriveReady: true,
      missingScopes: [],
      cuBudgetLimit: "100",
      lowCuThreshold: "10",
      maxConcurrentSessions: 2,
    },
    migration: {
      pageMode: "bound_auto_backup",
      recipientFingerprint: "fp-314",
      lastSyncedAt: "2026-07-03 16:00:00 UTC",
      syncState: "active",
      verificationState: "ciphertext_verified",
      generation: 2,
      lastCommittedRevision: "rev-314-1",
    },
    strategyLibrary: {
      source: "discovered",
      discoveredPath: "fertile/strategies/compiled",
      version: "2026-07-03",
      syncStatus: "discovered_from_drive",
      lastPullResult: "ok",
    },
    ...overrides,
  };
}

async function flush() {
  for (let i = 0; i < 24; i++) await Promise.resolve();
}

// ============================================================================
// 1. Static HTML & CSS verification: required business facts, risk notices,
//    responsive rules, and zero technical leaks
// ============================================================================
{
  const doc = parseHtml(setupHtml);
  // Required product names, data units, and risk warnings preserved
  assert.match(setupHtml, /EQUS\.MINI/);
  assert.match(setupHtml, /EQUS\.SUMMARY/);
  assert.match(setupHtml, /MBP-1/);
  assert.match(setupHtml, /Trades/);
  assert.match(setupHtml, /32 GiB/);
  assert.match(setupHtml, /CU/);
  assert.match(setupHtml, /纽约时间/);
  assert.match(setupHtml, /367 天/);
  assert.match(setupHtml, /导出的 rclone JSON 含 Google Drive 刷新令牌/);
  assert.match(setupHtml, /关闭交易授权会立即阻止新增委托，不会自动撤单或平仓/);
  assert.match(setupHtml, /停止新增委托不会自动撤单或平仓/);
  assert.match(setupHtml, /换月只切行情，不移动持仓/);
  assert.match(setupHtml, /导入策略不等于授权交易/);
  assert.match(setupHtml, /保存后保持停派，不会授予付费权限/);

  // #314 table example 1: backfill static subtitle has no daemon/shards/request batches
  const backfillSub = doc.getElementById("historyStatus").querySelector(".blockSub").textContent;
  assert.doesNotMatch(backfillSub, /分片|请求批次|常驻进程/);

  // #314 table example 3: research heading is exactly "研究调度" without v4
  const v4Heading = doc.getElementById("v4").querySelector("h2").textContent;
  assert.equal(v4Heading, "研究调度");

  // Responsive layout rules intact for desktop and mobile (720px / 540px)
  assert.match(setupCss, /@media\(max-width:720px\)/);
  assert.match(setupCss, /@media\(max-width:540px\)/);
  assert.match(setupCss, /overflow-wrap:anywhere/);
  assert.match(setupCss, /overflow-x:clip/);

  // Static default HTML text leaks zero forbidden technical terms
  assertNoTechnicalLeaks(visibleTabTexts(doc), "static-html");
}

// ============================================================================
// 2. #314 Table Examples (exact copy verification)
// ============================================================================
{
  const h = createHarness(async () => ({ ok: true, status: 200, headers: new Headers(), json: async () => ({}) }));

  // Example 1a: Waiting without specific reason -> "已保留进度，条件恢复后自动继续"
  const stWaitGeneric = makeBaseStatus({
    production: {
      ...makeBaseStatus().production,
      source_states: { databento: "waiting", ib: "waiting", theta: "running" },
      history: {
        databento: { reason: "", completed: 4, pending: 6, last_success: "2026-07-03T16:00:00Z" },
        ibkr: { reason: "realtime", completed: 5, pending: 3, last_success: "2026-07-03T16:00:00Z" },
        thetadata: { reason: "ready", completed: 10, pending: 0, last_success: "2026-07-03T16:00:00Z" },
      },
    },
  });
  h.ctx.render(stWaitGeneric);
  const rows = h.doc.getElementById("historySources").querySelectorAll(".sourceRow");
  assert.match(rows[0].textContent, /已保留进度，条件恢复后自动继续/);
  // Example 1b: Waiting with explicit reason prioritizes reason
  assert.match(rows[1].textContent, /等待原因：实时采集优先/);
  assert.match(rows[1].textContent, /已保留进度，条件恢复后自动继续/);
  // Normal running row stays clean without troubleshooting manual
  assert.match(rows[2].querySelector(".sourceGuide").textContent, /^正常运行$/);
  assertNoTechnicalLeaks(visibleTabTexts(h.doc), "backfill-examples");

  // Example 2a: IBKR Reference Market -> "行情通道 · Live（只读）" & "更换通道", NO legacy text
  assert.equal(h.doc.getElementById("marketSource").textContent, "行情通道 · Live（只读）");
  assert.equal(h.doc.getElementById("marketChannel").textContent, "行情通道 · Live（只读）");
  assert.equal(h.doc.getElementById("openChannels").textContent, "更换通道");
  assert.match(h.doc.getElementById("setMarketChannel").textContent, /更换通道/);
  assert.doesNotMatch(h.doc.getElementById("marketChannelRow").textContent, /三源版|换源前|旧网关|旧版独立行情/);

  // Example 2b: IBKR Paper active
  h.ctx.render(makeBaseStatus({ marketChannel: "paper" }));
  assert.equal(h.doc.getElementById("marketSource").textContent, "行情通道 · Paper（只读）");
  assert.equal(h.doc.getElementById("marketChannel").textContent, "行情通道 · Paper（只读）");

  // Example 2c: Legacy config user sees conditional migration hint
  h.ctx.render(makeBaseStatus({ marketChannel: null, ibkr: true }));
  assert.match(h.doc.getElementById("marketChannel").textContent, /旧版独立行情配置.*停用旧行情网关/);

  // Example 3a: Research missing directory -> "请连接研究目录"
  h.ctx.render(makeBaseStatus({
    researchV4: {
      saved: false, enabled: false, effective: false, accepting: false,
      active: null, unsettled: null, verified: null, blocked: null, at: null,
      reasons: ["unconfigured"],
      driveMapping: null,
      restrictedDriveReady: false,
      missingScopes: [],
    },
  }));
  assert.match(h.doc.getElementById("v4DriveMapping").textContent, /请连接研究目录/);
  assert.match(h.doc.getElementById("v4Reason").textContent, /请连接研究目录/);
  assert.match(h.doc.getElementById("v4State").textContent, /待核实/);
  assert.doesNotMatch(h.doc.getElementById("v4State").textContent, /活动会话 0/);

  // Example 3b: Research directory ready but missing/invalid Colab account -> "请核对 Colab 账号"
  h.ctx.render(makeBaseStatus({
    researchV4: {
      saved: false, enabled: false, effective: false, accepting: false,
      reasons: ["colab_identity"],
      driveMapping: { development: "research/development", inbox: "research/inbox", results: "research/results", holdout: "research/holdout" },
      restrictedDriveReady: true,
      missingScopes: ["drive.readonly", "https://www.googleapis.com/auth/drive.file", "research-out"],
    },
  }));
  assert.match(h.doc.getElementById("v4Reason").textContent, /请核对 Colab 账号/);
  assert.match(h.doc.getElementById("v4MissingScopes").textContent, /研究目录只读权限/);
  assert.match(h.doc.getElementById("v4MissingScopes").textContent, /结果目录受限写入权限/);
  assertNoTechnicalLeaks(visibleTabTexts(h.doc), "research-examples");
}

// ============================================================================
// 3. 6-Scenario Dynamic Scan: normal / blank / unauthorized / failed / expired / legacy
// ============================================================================
{
  // Scenario 1: Normal healthy production state
  const h1 = createHarness(async () => ({ ok: true, status: 200, headers: new Headers(), json: async () => ({}) }));
  h1.ctx.render(makeBaseStatus());
  assertNoTechnicalLeaks(visibleTabTexts(h1.doc), "1-normal");

  // Scenario 2: Blank unconfigured host
  const blank = makeBaseStatus({
    drive: false,
    databento: false,
    theta: false,
    ibkr: false,
    marketChannel: null,
    gateway: "stopped",
    channelGateways: { paper: "stopped", live: "stopped" },
    channels: {
      paper: { configured: false, armed: false, executing: false, authorizationEnabled: false, executionState: "stopped", blockReasons: ["credentials_missing"], entities: [], onboarding: { state: "unconfigured" }, worker: { mode: "off" }, marketReadOnlyPort: 4002, executionPort: 4003, subAccountCount: 0, activeFences: 0, quarantinedSymbols: 0 },
      live: { configured: false, armed: false, executing: false, authorizationEnabled: false, executionState: "stopped", blockReasons: ["credentials_missing"], entities: [], onboarding: { state: "unconfigured" }, worker: { mode: "off" }, marketReadOnlyPort: 4001, executionPort: 4004, subAccountCount: 0, activeFences: 0, quarantinedSymbols: 0 },
    },
    production: {
      databento: false, ib: false, theta: "off", budget_gib: 32, ib_lines: 100, ib_reserve: 5, ib_usage: 0,
      references_only: true, remote: false, source_states: {}, history: {},
      storage_status: { encryption: "plaintext", state: "not_uploaded" },
      market_intent: { mode: "idle", reason: "intent_pending", roots: {} },
      drive_layout: null,
      equity_catalog: { active_count: 0, delisted_count: 0, pending_sync_count: 0, symbols: [] },
    },
    researchV4: { saved: false, enabled: false, effective: false, accepting: false, reasons: ["unconfigured"], driveMapping: null, restrictedDriveReady: false, missingScopes: [] },
    migration: { pageMode: "first_bind", syncState: "idle", verificationState: "unverified" },
    strategyLibrary: { source: "none", syncStatus: "unconfigured" },
  });
  h1.ctx.render(blank);
  assertNoTechnicalLeaks(visibleTabTexts(h1.doc), "2-blank");

  // Scenario 3: Unauthorized / expired session -> clean Chinese auth notice, console locked
  const hAuth = createHarness(async (_url, init) => {
    const body = JSON.parse(init.body);
    if (body.action === "login") {
      return { ok: true, status: 200, headers: new Headers(), json: async () => ({ session: "s-auth", expiresIn: 3600, status: makeBaseStatus() }) };
    }
    if (body.action === "list") {
      return { ok: true, status: 200, headers: new Headers(), json: async () => ({ snapshots: [] }) };
    }
    return {
      ok: false,
      status: 401,
      headers: new Headers(),
      json: async () => ({ error: "auth" }),
    };
  });
  const authLogin = hAuth.doc.getElementById("auth");
  authLogin.elements.namedItem("key").value = "admin-key";
  authLogin.dispatchEvent({ type: "submit" });
  await flush();
  assert.equal(hAuth.doc.getElementById("console").hidden, false);
  hAuth.doc.getElementById("refresh").dispatchEvent({ type: "click" });
  await flush();
  assert.equal(hAuth.doc.getElementById("console").hidden, true);
  assert.match(hAuth.doc.getElementById("message").textContent, /会话已过期|管理员密钥无效/);
  assertNoTechnicalLeaks(hAuth.doc.getElementById("message").textContent, "3-unauthorized");

  // Scenario 4: Failed / blocked state with raw backend enums, raw field names & unknown error + trace_id
  let mockApiReply = null;
  const hFail = createHarness(async (_url, init) => {
    const body = JSON.parse(init.body);
    if (body.action === "login") {
      return { ok: true, status: 200, headers: new Headers(), json: async () => ({ session: "s-fail", expiresIn: 3600, status: makeBaseStatus() }) };
    }
    if (body.action === "list" && !mockApiReply) {
      return { ok: true, status: 200, headers: new Headers(), json: async () => ({ snapshots: [] }) };
    }
    if (body.action === "market-availability") {
      return {
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => ({
          availability: [
            { kind: "分钟线", source: "Databento", reason: "unknown_provider_edge_case", gap_state: "no_local_record" },
          ],
        }),
      };
    }
    if (body.action === "age-unlock-preview") {
      return {
        ok: true,
        status: 200,
        headers: new Headers(),
        json: async () => ({
          preview: {
            ticket: "t-1",
            existing_config_present: true,
            diff: [
              { field: "production.eq_mini_end", local: "2025-12-31", incoming: "2026-06-30" },
              { field: "archive_theta", local: false, incoming: true },
              { field: "cu_budget_limit", local: "80", incoming: "120" },
            ],
          },
        }),
      };
    }
    return mockApiReply;
  });
  const authForm = hFail.doc.getElementById("auth");
  authForm.elements.namedItem("key").value = "admin-key";
  authForm.dispatchEvent({ type: "submit" });
  await flush();

  // Render blocked channels with raw enums + unknown enum + missing capital
  const blockedStatus = makeBaseStatus({
    channels: {
      paper: {
        ...makeBaseStatus().channels.paper,
        authorizationEnabled: true,
        executionState: "blocked",
        blockReasons: [
          "missing_parent_risk_profile",
          "reconciliation_or_quarantine_block",
          "unmapped_internal_fault_code",
        ],
        entities: [
          {
            id: "paper-alpha",
            enabled: false,
            children: [
              { id: "sub-1", plan: "demo", capital: null, risk: null, mode: "watch", enabled: false },
            ],
          },
        ],
        targetAccountId: "paper-alpha",
      },
      live: {
        ...makeBaseStatus().channels.live,
        authorizationEnabled: false,
        legacyTemporaryDetected: true,
        executionState: "blocked",
        blockReasons: ["legacy_temporary_authorization_not_migrated"],
      },
    },
  });
  hFail.ctx.render(blockedStatus);
  assert.match(hFail.doc.getElementById("paperBlockReasons").textContent, /尚未设置账户风控/);
  assert.match(hFail.doc.getElementById("paperBlockReasons").textContent, /存在对账未清洁或外部持仓隔离/);
  assert.doesNotMatch(hFail.doc.getElementById("paperBlockReasons").textContent, /missing_parent_risk_profile|reconciliation_or_quarantine_block|unmapped_internal_fault_code/);
  assert.match(hFail.doc.getElementById("channelBindings").textContent, /资金 待核实/);
  assert.doesNotMatch(hFail.doc.getElementById("channelBindings").textContent, /资金 0/);
  assert.doesNotMatch(hFail.doc.getElementById("paperChannel").textContent, /4002|4003/);
  assert.doesNotMatch(hFail.doc.getElementById("liveChannel").textContent, /4001|4004/);

  // Trigger unknown error with safe trace ID -> actionable fallback + trace ID, zero raw enum
  mockApiReply = {
    ok: false,
    status: 500,
    headers: new Headers({ "X-Trace-Id": "tr-20270102-ok99" }),
    json: async () => ({ error: "unmapped_internal_fault_code" }),
  };
  hFail.doc.getElementById("reload").dispatchEvent({ type: "click" });
  await flush();
  assert.equal(
    hFail.doc.getElementById("message").textContent,
    "操作未能完成，请刷新状态后重试（追踪编号：tr-20270102-ok99）"
  );

  // Trigger unknown error with UNSAFE trace ID (path traversal / stack trace) -> trace ID stripped!
  mockApiReply = {
    ok: false,
    status: 500,
    headers: new Headers({ "X-Trace-Id": "../../etc/passwd" }),
    json: async () => ({ error: "Traceback (most recent call last): ValueError: bad", trace_id: "/var/log/secret" }),
  };
  hFail.doc.getElementById("reload").dispatchEvent({ type: "click" });
  await flush();
  assert.equal(hFail.doc.getElementById("message").textContent, "操作未能完成，请刷新状态后重试");

  // Trigger #324/#326/#322 recheck error codes -> clear Chinese business copy, zero raw snake_case enum or filename leak
  for (const [code, expectedRe] of [
    ["legacy_migration_required", /旧版加密存储格式.*版本升级迁移/],
    ["cross_batch_inconsistent", /不同批次.*跨批次拼装恢复/],
    ["remote_changed_refresh_preview", /远端备份批次已更新.*重新预览/],
    ["migration_unlock_required", /待接管的加密备份.*解锁并恢复/],
    ["old_writer_active_or_unconfirmed", /旧生产机仍在写入.*只读预览/],
    ["takeover_isolation_confirmation_required", /旧生产机已停止写入并完成隔离/],
    ["business_ledger_unavailable", /本机业务账本损坏或不可读/],
    ["ledger_schema_incompatible", /本机业务账本结构.*不兼容/],
    ["ledger_unreadable", /本机业务账本不可读/],
    ["preview_only_old_writer_active", /旧生产机仍在写入.*只读预览/],
    ["legacy_history_tick_unsupported", /暂不支持历史逐笔\/盘口回补/],
    ["remote_changed_during_unlock", /远端备份状态已变化.*未写入远端/],
  ]) {
    mockApiReply = {
      ok: false,
      status: 409,
      headers: new Headers(),
      json: async () => ({ error: code }),
    };
    hFail.doc.getElementById("reload").dispatchEvent({ type: "click" });
    await flush();
    const shown = hFail.doc.getElementById("message").textContent;
    assert.match(shown, expectedRe, `Expected business copy for ${code}, got: ${shown}`);
    assert.doesNotMatch(shown, new RegExp(`\\b${code}\\b`), `Raw enum ${code} must not leak`);
    assert.doesNotMatch(shown, /subaccounts\.sqlite3/i, `Internal sqlite filename must not leak for ${code}`);
  }

  // Verify #ageConfirmTakeoverIsolated defaults unchecked and historical Tick options remain disabled & concise
  const isoCheckbox = hFail.doc.getElementById("ageConfirmTakeoverIsolated");
  assert.ok(isoCheckbox, "#ageConfirmTakeoverIsolated must exist");
  assert.equal(isoCheckbox.checked, false, "#ageConfirmTakeoverIsolated must default unchecked");
  for (const selId of ["eqTickTradesMode", "eqTickMbp1Mode"]) {
    const sel = hFail.doc.getElementById(selId);
    const byVal = Object.fromEntries(sel.options.map((o) => [o.value, o]));
    assert.equal(byVal.history.disabled, true, `${selId} history must stay disabled`);
    assert.equal(byVal.live_and_history.disabled, true, `${selId} live_and_history must stay disabled`);
    assert.match(byVal.history.textContent, /当前适配器暂不支持历史逐笔\/盘口回补/);
  }

  // Trigger market query with unknown reason -> sanitized Chinese fallback
  const mq = hFail.doc.getElementById("marketQuery");
  mq.elements.namedItem("symbol").value = "AAPL";
  mq.dispatchEvent({ type: "submit" });
  await flush();
  assert.match(hFail.doc.getElementById("marketResult").textContent, /暂时无法核对/);
  assert.doesNotMatch(hFail.doc.getElementById("marketResult").textContent, /unknown_provider_edge_case/);

  // Trigger age-unlock-preview -> diff preview maps raw field names to Chinese labels!
  const unlockForm = hFail.doc.getElementById("ageUnlockForm");
  unlockForm.elements.namedItem("identity").value = "AGE-SECRET-KEY-1SYNTHETICTESTVALUE";
  unlockForm.dispatchEvent({ type: "submit" });
  await flush();
  const diffText = hFail.doc.getElementById("ageDiffPreview").textContent;
  assert.match(diffText, /MINI 历史截止日.*2025-12-31.*2026-06-30/);
  assert.match(diffText, /ThetaData 逐笔、期权链和研究明细归档/);
  assert.match(diffText, /研究 CU 预算上限/);
  assert.doesNotMatch(diffText, /eq_mini_end|archive_theta|cu_budget_limit/);
  assertNoTechnicalLeaks(visibleTabTexts(hFail.doc), "4-failed-and-blocked");

  // Scenario 5: Expired / stale state
  const expiredStatus = makeBaseStatus({
    production: {
      ...makeBaseStatus().production,
      market_intent: {
        mode: "active",
        reason: "ok",
        active: "gen-1",
        preview: "gen-2",
        preview_expired: true,
        roots: { futures: ["ES"], indexes: ["SPX"], focus: ["SPY"] },
        preview_groups: {
          futures: { source_file: "fertile/config/futures-roots.csv", candidate_count: 1, candidate: ["ES"], added: [], removed: [], unchanged: ["ES"] },
        },
      },
      reference_status: { stale: true, generation: "gen-1" },
    },
    researchV4: {
      ...makeBaseStatus().researchV4,
      reasons: ["missing_or_stale"],
    },
    migration: {
      ...makeBaseStatus().migration,
      oauthStatus: "revoked",
    },
  });
  h1.ctx.render(expiredStatus);
  assert.equal(h1.doc.getElementById("intentExpiryNotice").hidden, false);
  assert.match(h1.doc.getElementById("intentExpiryNotice").textContent, /预览已过期/);
  assertNoTechnicalLeaks(visibleTabTexts(h1.doc), "5-expired-stale");

  // Scenario 6: Legacy migration state (legacy IBKR, legacy crypt storage, legacy root, legacy temp auth)
  const legacyStatus = makeBaseStatus({
    marketChannel: null,
    ibkr: true,
    gateway: "external",
    channels: {
      ...makeBaseStatus().channels,
      live: {
        ...makeBaseStatus().channels.live,
        legacyTemporaryDetected: true,
        blockReasons: ["legacy_temporary_authorization_not_migrated"],
      },
    },
    production: {
      ...makeBaseStatus().production,
      storage_status: { encryption: "legacy_crypt", state: "uploaded", migration: { state: "running" } },
      drive_layout: { layout_mode: "legacy_config", directories: { config: { status: "present", entries: 3 } }, external_sources: [], anomalies: [] },
    },
    migration: {
      pageMode: "unlock_restore",
      rootConfirmationRequired: true,
      rootNotice: "setup_root_config_only",
      syncState: "pending_sync",
      verificationState: "unverified",
      plainRestored: { revision: "rev-old", risk_rules_count: 2, strategy_bindings_count: 1, storage_budget: { budget_gib: 32 } },
    },
  });
  h1.ctx.render(legacyStatus);
  assert.match(h1.doc.getElementById("marketChannel").textContent, /旧版独立行情配置/);
  assert.match(h1.doc.getElementById("driveMigrationNotice").textContent, /旧版配置目录.*确认一次共同根目录/);
  assert.match(h1.doc.getElementById("storageEncryptionStatus").textContent, /旧版加密主盘.*迁移中/);
  assertNoTechnicalLeaks(visibleTabTexts(h1.doc), "6-legacy-migration");
}

console.log("PASS #314 simplified setup UI copy, 3 table examples, 6-scenario leak scan, error fallback, and risk notices");
