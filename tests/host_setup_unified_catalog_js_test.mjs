// Standalone Node.js DOM regression suite for #310:
// - Unified 4-class symbol catalog panel & one-click Drive preview (confirm/cancel/unchanged/expired/4 tracks)
// - Removal of #permissionsPanel, eq_unmetered, eq_official, eq_definitions, eq_archive, and all *_cross_device/*_hosted_colab checkboxes
// - 4-asset-class progressive UI (Option -> ThetaData 7-row table, Indi -> IBKR index-only, Equity -> Databento 4-mode MINI + SUMMARY + separated Trades/MBP-1, Futures -> IBKR dated contracts)
// - IBKR single shared 95-line budget (100 - max(reserve, 5)) with Indi + Futures + rollover overlap
// - External Drive sources table with pause/resume & anomaly isolation
// - Plaintext data/history storage status & read-only strategy-derived tradable targets view (SPY vs VIX)

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import path from "node:path";
import vm from "node:vm";

const repoRoot = path.resolve(path.dirname(new URL(import.meta.url).pathname), "..");
const indexHtml = readFileSync(path.join(repoRoot, "deploy/setup/index.html"), "utf8");
const setupJs = readFileSync(path.join(repoRoot, "deploy/setup/setup.js"), "utf8");
const researchJs = readFileSync(path.join(repoRoot, "deploy/setup/research.js"), "utf8");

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
    this.dataset = {};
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
      if (this._value && opts.some((o) => o.value === this._value)) return this._value;
      if (opts.some((o) => o.value === this._value)) return this._value;
      const sel = opts.find((o) => o.defaultSelected) || opts[0];
      return sel ? sel.value : this._value;
    }
    return this._value;
  }
  set value(v) {
    this._value = String(v ?? "");
  }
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
      if (typeof node === "string") {
        this._text += node;
      } else if (node) {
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
  scrollIntoView() {}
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
  if (sel.startsWith("[") && sel.endsWith("]")) {
    const inner = sel.slice(1, -1);
    const [k, v] = inner.split("=");
    if (v === undefined) return Object.hasOwn(el.attributes, k) || (k === "open" && el.open);
    return el.attributes[k] === v.replace(/^["']|["']$/g, "");
  }
  if (sel === "button:not([type=button])") {
    return el.tagName === "BUTTON" && el.type !== "button";
  }
  if (sel === "details[open]") return el.tagName === "DETAILS" && el.open;
  if (sel === 'input[name="indexes"]') return el.tagName === "INPUT" && el.name === "indexes";
  if (sel === "input[type=date]") return el.tagName === "INPUT" && el.type === "date";
  return el.tagName === sel.toUpperCase();
}

function parseHtml(html) {
  const doc = {
    root: new FakeElement("DOCUMENT", {}, null),
    listeners: new Map(),
    visibilityState: "visible",
    activeElement: null,
    createElement(tag) { return new FakeElement(tag, {}, doc); },
    getElementById(id) {
      const find = (n) => {
        if (n.id === id) return n;
        for (const c of n.children) {
          const hit = find(c);
          if (hit) return hit;
        }
        return null;
      };
      return find(this.root);
    },
    querySelectorAll(sel) { return this.root.querySelectorAll(sel); },
    querySelector(sel) { return this.root.querySelector(sel); },
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    },
    get forms() { return this.root.querySelectorAll("form"); },
  };
  const voidTags = new Set(["meta", "link", "input", "br", "hr", "img", "col", "source", "area", "base"]);
  const stack = [doc.root];
  const re = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9-]+)\s*>|<([a-zA-Z0-9-]+)((?:\s+[^<>]*?)?)(\/?)\s*>|([^<]+)/g;
  let m;
  while ((m = re.exec(html))) {
    if (m[1]) {
      const closing = m[1].toUpperCase();
      while (stack.length > 1) {
        const top = stack.pop();
        if (top.tagName === closing) break;
      }
    } else if (m[2]) {
      const tag = m[2].toLowerCase();
      const rawAttrs = m[3] || "";
      const selfClose = !!m[4] || voidTags.has(tag);
      const attrs = {};
      const attrRe = /([a-zA-Z0-9:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
      let am;
      while ((am = attrRe.exec(rawAttrs))) {
        attrs[am[1]] = am[2] ?? am[3] ?? am[4] ?? true;
      }
      const el = new FakeElement(tag, attrs, doc);
      stack[stack.length - 1].append(el);
      if (!selfClose) stack.push(el);
    } else if (m[5]) {
      const top = stack[stack.length - 1];
      if (top.children.length === 0) top._text += m[5];
    }
  }
  return doc;
}

class FakeFormData {
  constructor(form) {
    this._entries = [];
    for (const el of form.elements) {
      if (!el.name || el.disabled) continue;
      if (el.type === "checkbox" || el.type === "radio") {
        if (el.checked) this._entries.push([el.name, el.value || "on"]);
      } else if (el.type === "file") {
        if (el.files?.[0]) this._entries.push([el.name, el.files[0]]);
      } else if (el.type !== "button" && el.type !== "submit") {
        this._entries.push([el.name, el.value]);
      }
    }
  }
  has(k) { return this._entries.some(([key]) => key === k); }
  get(k) { return this._entries.find(([key]) => key === k)?.[1] ?? null; }
  getAll(k) { return this._entries.filter(([key]) => key === k).map(([, v]) => v); }
  [Symbol.iterator]() { return this._entries[Symbol.iterator](); }
}

function flushMicrotasks() {
  return new Promise((r) => setTimeout(r, 10));
}

function jsonResponse(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => null },
    async json() { return body; },
  };
}

function makeStatus(prodOverrides = {}, channelOverrides = {}) {
  const production = {
    ib: true,
    ib_license: "private-underlying",
    indexes: ["SPX", "VIX"],
    vx: false,
    ib_futures: [],
    ib_lines: 100,
    ib_reserve: 2,
    ib_indi_enabled: true,
    ib_indi_live: true,
    ib_indi_history: true,
    ib_indi_history_start: "2024-03-01",
    ib_indi_history_end: "",
    ib_futures_enabled: true,
    ib_futures_live: true,
    ib_futures_history: true,
    ib_futures_history_start: "2024-04-01",
    ib_futures_history_end: "",
    theta: "pro",
    theta_license: "private-options",
    theta_history_start: "2023-06-01",
    theta_history_end: "",
    theta_effective_items: {
      chain: { enabled: true, eligible: true },
      daily_oi: { enabled: true, eligible: true },
      minute_ohlcv: { enabled: true, eligible: true },
      historical_trade_quote: { enabled: true, eligible: true },
      eod_greeks: { enabled: true, eligible: true },
      minute_greeks: { enabled: true, eligible: true },
      live_trades: { enabled: false, eligible: true, live_only: true },
    },
    databento: true,
    databento_license: "private-equities",
    eq_mini_mode: "live_only",
    eq_mini_start: "",
    eq_mini_end_mode: "continuous",
    eq_mini_end: "",
    eq_daily: true,
    eq_daily_start: "2020-01-01",
    eq_daily_end_mode: "fixed",
    eq_daily_end: "2024-12-31",
    eq_tick_trades_mode: "live",
    eq_tick_mbp1_mode: "live",
    asset_sources: { option: "thetadata", indi: "ibkr", equity: "databento", futures: "ibkr" },
    source_profiles: {},
    archive_ib: true,
    archive_theta: true,
    budget_gib: 32,
    macro_source: "",
    macro_license: "",
    macro_until: "",
    news_text: false,
    research_snapshot: false,
    market_requests_enabled: false,
    market_requests_new_history: false,
    market_requests_feedback: false,
    market_requests_priority: 1,
    market_requests_ttl_days: 1,
    remote: true,
    external: false,
    research_folders: false,
    market_requests_folders: false,
    references_only: true,
    ib_usage: 88,
    ibkr_shared_budget: {
      total_lines: 100,
      user_reserve: 2,
      system_min_reserve: 5,
      effective_reserve: 5,
      shared_limit: 95,
      usable_lines: 95,
      indi_used: 20,
      futures_used: 58,
      roll_overlap: 10,
      total_used: 88,
      remaining: 7,
      over_budget: false,
    },
    equity_catalog: {
      active_count: 2,
      delisted_count: 1,
      pending_sync_count: 0,
      last_sync_at: "2026-01-01T12:00:00Z",
      active_symbols: ["AAPL", "SPY"],
      delisted_symbols: ["OLDCO"],
      symbols: [
        { symbol: "AAPL", venue: "XNAS", asset: "stock", status: "active", effective_date: "2020-01-02", delist_date: "", sync_state: "synced" },
        { symbol: "OLDCO", venue: "XNYS", asset: "stock", status: "delisted", effective_date: "2020-01-02", delist_date: "2025-02-15", sync_state: "synced" },
      ],
    },
    drive_layout: {
      layout_mode: "standard",
      directories: { config: { status: "present", entries: 3 }, history: { status: "present", entries: 1 } },
      external_sources: [
        { source: "fed", category: "macro", status: "ok", paused: false, package_count: 5, imported_count: 3 },
      ],
      anomalies: [
        { bucket: "fundamentals", source: "unknown_vendor", reason: "unknown_source", detail: "未知外部来源目录 unknown_vendor，已隔离跳过" },
      ],
    },
    storage_status: {
      encryption: "plaintext",
      history_path: "data/history",
      state: "recoverable",
      cross_device_gate_removed: true,
      hosted_colab_gate_removed: true,
      migration: { state: "idle", legacy_preserved: true },
    },
    catalog_tracks: {
      drive_sync: { state: "synced", detail: "Drive 连接正常，目录已读取", next_step: "" },
      catalog_effective: { state: "preview_pending", detail: "已读取候选清单，尚未应用生效", next_step: "点击确认应用变更" },
      market_collection: { state: "running", detail: "已启用的数据源均在采集中", next_step: "" },
      subscription_receipt: { state: "pending_verification", detail: "待核验", next_step: "请等待开市或核对权限" },
    },
    market_intent: {
      mode: "active",
      reason: "intent_preview",
      active: "gen-old",
      preview: "gen-new",
      checked: Date.now() * 1e6,
      applied: Date.now() * 1e6,
      can_rollback: false,
      is_first_apply: false,
      unchanged: false,
      preview_expired: false,
      roots: { futures: ["ES"], indexes: ["SPX"], focus: ["SPY"] },
      active_focus: ["SPY"],
      focus: ["SPY", "QQQ"],
      diff: { equities: { add: ["MSFT"], remove: [] }, futures: { add: ["NQ"], remove: [] }, indexes: { add: ["VIX"], remove: [] }, focus: { add: ["QQQ"], remove: [] } },
      preview_groups: {
        equities: { source_file: "fertile/config/equity-symbols.csv", remote_staged: true, candidate_count: 3, candidate: ["AAPL", "MSFT", "SPY"], added: ["MSFT"], removed: [], unchanged: ["AAPL", "SPY"], quarantined: [{ symbol: "BAD!EQ", reason: "股票/ETF 代码格式不合法" }] },
        futures: { source_file: "fertile/config/futures-roots.csv", candidate_count: 2, candidate: ["ES", "NQ"], added: ["NQ"], removed: [], unchanged: ["ES"], quarantined: [{ symbol: "BADFUT", reason: "不在受支持策略范围内" }] },
        indexes: { source_file: "fertile/config/index-roots.csv", candidate_count: 2, candidate: ["SPX", "VIX"], added: ["VIX"], removed: [], unchanged: ["SPX"], quarantined: [] },
        focus: { source_file: "fertile/config/option-focus-underlyings.csv", candidate_count: 2, candidate: ["SPY", "QQQ"], added: ["QQQ"], removed: [], unchanged: ["SPY"], quarantined: [] },
      },
    },
    reference_status: {
      stale: false,
      generation: "gen-old",
      configured: 3,
      resolved: 3,
      licensed: 3,
      gaps: 0,
      asof: Date.now() * 1e6,
      counts: { requested: 3, confirmed: 3, realtime: 3, realtime_futures: 2, realtime_indexes: 1, delayed: 0, denied: 0, silent: 0, releasing: 0 },
      allocation: { futures: 2, indexes: 1, breadth: 0, free: 92 },
      history: { window: 7, queued: 0, blocked: 0, conflicts: 0 },
      history_slots: 10,
      monitoring_evidence: true,
      monitors: 1,
      unavailable_monitors: 0,
      review: {},
      target_futures_met: false,
      target_names: ["ES-20270319", "SPX"],
      targets: [
        { name: "ES-20270319", asset: "future", last_trade_date: "2027-03-19", next_roll_date: "2027-03-11", state: "realtime" },
      ],
    },
    source_states: { databento: "running", ib: "running", theta: "running" },
    ...prodOverrides,
  };
  return {
    revision: "rev-310",
    drive: true,
    ibkr: true,
    theta: true,
    databento: true,
    library: false,
    manualSync: false,
    source: "ib",
    mode: "paper",
    gateway: "ready",
    marketChannel: "paper",
    channelGateways: { paper: "ready", live: "stopped" },
    signals: false,
    orders: false,
    auto: false,
    sdk: true,
    selected: false,
    failure: "",
    production,
    channels: {
      paper: {
        configured: true,
        armed: false,
        probed: false,
        simulated: false,
        executionPort: 4003,
        marketReadOnlyPort: 4002,
        subAccountCount: 1,
        quarantinedSymbols: 0,
        activeFences: 0,
        authorizationEnabled: false,
        authorizationMode: "off",
        executionState: "stopped",
        executing: false,
        blockReasons: ["authorization_disabled"],
        onboarding: { state: "ready", alias: "ent_paper" },
        entities: [
          {
            id: "ent_paper",
            enabled: true,
            children: [{ id: "sub1", plan: "strat_spy_vol", version: "v2.1", digest: "abc", bindingRevision: 1, capital: "10000", risk: "r1", mode: "signal_only", enabled: true, switch: "steady" }],
            tradableTargets: {
              trade_targets: [{ symbol: "SPY", con_id: 756733, order_allowed: true, block_reason: "", strategies: [{ strategy_id: "strat_spy_vol", strategy_version: "v2.1" }] }],
              reference_inputs: [{ symbol: "VIX", strategies: [{ strategy_id: "strat_spy_vol", strategy_version: "v2.1" }] }],
            },
          },
        ],
        tradableTargets: {
          trade_targets: [{ symbol: "SPY", con_id: 756733, order_allowed: true, block_reason: "", strategies: [{ strategy_id: "strat_spy_vol", strategy_version: "v2.1" }] }],
          reference_inputs: [{ symbol: "VIX", strategies: [{ strategy_id: "strat_spy_vol", strategy_version: "v2.1" }] }],
        },
        ...channelOverrides.paper,
      },
      live: {
        configured: false,
        armed: false,
        probed: false,
        simulated: false,
        executionPort: 4004,
        marketReadOnlyPort: 4001,
        subAccountCount: 0,
        quarantinedSymbols: 0,
        activeFences: 0,
        authorizationEnabled: false,
        authorizationMode: "off",
        executionState: "stopped",
        executing: false,
        blockReasons: ["authorization_disabled"],
        onboarding: { state: "unconfigured", alias: null },
        entities: [],
        tradableTargets: { trade_targets: [], reference_inputs: [] },
      },
    },
  };
}

function boot(fetchImpl) {
  const doc = parseHtml(indexHtml);
  const sandbox = {
    document: doc,
    window: { addEventListener() {}, BroadcastChannel: null },
    location: { pathname: "/", hash: "", replace() {}, reload() {} },
    FormData: FakeFormData,
    Option: (label, val) => {
      const o = doc.createElement("option");
      o.textContent = label;
      o.value = val;
      return o;
    },
    AbortController,
    AbortSignal,
    Intl,
    Date,
    setTimeout: () => 1,
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
    confirm: () => true,
    fetch: fetchImpl,
    console,
  };
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(setupJs, sandbox, { filename: "setup.js" });
  vm.runInContext(researchJs, sandbox, { filename: "research.js" });
  return { doc };
}

// Execute end-to-end UI regression assertions
const calls = [];
let serverStatus = makeStatus();
const { doc } = boot(async (url, init) => {
  if (url === "/api/session") return jsonResponse(200, { expires_in: 3600 });
  const req = JSON.parse(init.body);
  calls.push(req);
  if (req.action === "login") return jsonResponse(200, { session: "tok-310", expires_in: 3600, status: serverStatus });
  if (req.action === "list") return jsonResponse(200, { snapshots: [] });
  if (req.action === "status") return jsonResponse(200, { status: serverStatus });
  if (req.action === "migrate-history-plaintext") {
    serverStatus.production.storage_status = {encryption:"plaintext",state:"verified",migration:{state:"switched"}};
    return jsonResponse(200, { status: serverStatus, migration: {switched:true, config_sync:{synced:false,state:"pending_sync"}} });
  }
  if (req.action === "external-source-toggle") {
    serverStatus.production.drive_layout.external_sources[0].paused = req.args.paused;
    return jsonResponse(200, { status: serverStatus });
  }
  if (req.action === "market-intent") {
    if (req.args.operation === "cancel_preview") {
      serverStatus.production.market_intent.preview = null;
      serverStatus.production.market_intent.preview_groups = null;
    }
    return jsonResponse(200, { status: serverStatus });
  }
  if (req.action === "production") {
    serverStatus.production = { ...serverStatus.production, ...req.args.value };
    serverStatus.revision = "rev-311";
    return jsonResponse(200, { status: serverStatus });
  }
  return jsonResponse(200, { status: serverStatus });
});

// Login
const auth = doc.getElementById("auth");
auth.elements.namedItem("key").value = "synthetic-admin-key";
auth.dispatchEvent({ type: "submit" });
await flushMicrotasks();

// 1. Removed manual permission UI & removed Databento/cross-device/hosted checkboxes MUST NOT exist
assert.equal(doc.getElementById("permissionsPanel"), null);
assert.equal(doc.getElementById("permissionForm"), null);
const form = doc.getElementById("collectForm");
for (const removed of [
  "eq_unmetered", "eq_official", "eq_definitions", "eq_archive",
  "eq_cross_device", "eq_hosted_colab", "ib_cross_device", "ib_hosted_colab",
  "theta_cross_device", "theta_hosted_colab", "macro_cross_device", "macro_hosted_colab"
]) {
  assert.equal(form.elements.namedItem(removed), null, `${removed} must be removed from UI`);
}

// 2. Always-visible active catalog + full 4-group candidate preview + 4 separate status tracks
assert.match(doc.getElementById("activeCatalogView").textContent, /Equity.*在采 2.*已退市 1/);
assert.match(doc.getElementById("activeCatalogView").textContent, /Futures.*ES/);
assert.match(doc.getElementById("activeCatalogView").textContent, /Indi.*SPX/);
assert.match(doc.getElementById("activeCatalogView").textContent, /Option.*SPY/);
assert.equal(doc.getElementById("previewCatalogPanel").hidden, false);
assert.match(doc.getElementById("previewCatalogView").textContent, /来源：equity-symbols\.csv/);
assert.match(doc.getElementById("previewCatalogView").textContent, /BAD!EQ.*股票\/ETF 代码格式不合法/);
assert.match(doc.getElementById("previewCatalogView").textContent, /来源：futures-roots\.csv/);
assert.doesNotMatch(doc.getElementById("previewCatalogView").textContent, /fertile\/config\//);
assert.match(doc.getElementById("previewCatalogView").textContent, /BADFUT.*不在受支持策略范围内/);
assert.match(doc.getElementById("previewCatalogView").textContent, /推导出的期权优先系列：SPY, QQQ/);
assert.match(doc.getElementById("previewCatalogView").textContent, /当前实际订阅定月合约：ES-20270319/);
assert.match(doc.getElementById("trackSubscriptionReceipt").textContent, /待核验/);
assert.equal(doc.getElementById("intentPreview").textContent, "从 Drive 读取并预览");
assert.equal(doc.getElementById("intentActivate").textContent, "确认应用变更");
assert.ok(doc.getElementById("legacyRouteCompat"), "legacy manual conId import must be folded under #legacyRouteCompat");
assert.equal(doc.getElementById("legacyRouteCompat").open, false);
assert.match(doc.getElementById("routeRow").textContent, /策略派生执行路由/);
assert.match(indexHtml, /自动解析已连接主盘历史目录/);
assert.match(indexHtml, /仅使用单主目录/);

// Cancel preview hides candidate preview panel
doc.getElementById("intentCancelPreview").dispatchEvent({ type: "click" });
await flushMicrotasks();
assert.equal(doc.getElementById("previewCatalogPanel").hidden, true);

// 3. 4-asset-class progressive UI, ThetaData 7-row table, Indi/Futures isolation, IBKR shared 95-line budget
assert.equal(doc.getElementById("providerOptionTheta").hidden, false);
assert.equal(form.elements.namedItem("theta_item_live_trades").checked, false);
assert.equal(form.elements.namedItem("theta_item_minute_greeks").checked, true);
assert.match(doc.getElementById("ibSharedBudgetDetail").textContent, /总行情线 100.*生效预留 5.*最多常驻 95 条.*Indi 20 \+ Futures 58 \+ 换月重叠 10/);
assert.match(doc.getElementById("ibFuturesContracts").textContent, /ES-20270319.*最后交易日 2027-03-19.*下一换月 2027-03-11.*绝不自动移动持仓/s);

// Deselecting Option source hides ThetaData provider panel and shows switch preview
const optSel = form.elements.namedItem("asset_source_option");
optSel.value = "";
optSel.dispatchEvent({ type: "change" });
assert.equal(doc.getElementById("providerOptionTheta").hidden, true);
assert.equal(doc.getElementById("sourceSwitchPreview").hidden, false);
assert.match(doc.getElementById("sourceSwitchPreview").textContent, /Option.*将从「ThetaData」切换为「不采集」.*保留统一标的清单与交易授权/);
optSel.value = "thetadata";
optSel.dispatchEvent({ type: "change" });
assert.equal(doc.getElementById("providerOptionTheta").hidden, false);

// 4. Streamlined Equity -> Databento (MINI live_only + SUMMARY fixed end + Trades vs MBP-1 + plan preview)
assert.equal(form.elements.namedItem("eq_mini_mode").value, "live_only");
assert.equal(doc.getElementById("eqDailyEndRow").hidden, false);
assert.equal(doc.getElementById("eqMiniEndRow").hidden, true);
assert.match(doc.getElementById("equityCatalogSummary").textContent, /在采 2.*已退市 1.*待同步 0/);
assert.match(doc.getElementById("equityPlanPreview").textContent, /MINI 分钟线：仅实时流（绝不请求历史分钟）/);
assert.match(doc.getElementById("equityPlanPreview").textContent, /SUMMARY 日线：起点 2020-01-01 → 2024-12-31/);
assert.match(doc.getElementById("equityPlanPreview").textContent, /Trades 仅实时（实时可用）.*MBP-1 仅实时（实时可用）/);
assert.match(doc.getElementById("equityPlanPreview").textContent, /当前适配器暂不支持历史逐笔\/盘口回补/);
assert.doesNotMatch(doc.getElementById("equityPlanPreview").textContent, /Trades=live/);
// Recheck #7: Historical Trades & MBP-1 options MUST be explicitly disabled and labeled unavailable in UI
for (const selId of ["eqTickTradesMode", "eqTickMbp1Mode"]) {
  const sel = doc.getElementById(selId);
  const byVal = Object.fromEntries(sel.options.map((o) => [o.value, o]));
  assert.equal(byVal.off.disabled, false, `${selId} off must be enabled`);
  assert.equal(byVal.live.disabled, false, `${selId} live must be enabled`);
  assert.equal(byVal.history.disabled, true, `${selId} history must be disabled`);
  assert.equal(byVal.live_and_history.disabled, true, `${selId} live_and_history must be disabled`);
  assert.match(byVal.history.textContent, /当前适配器暂不支持历史逐笔\/盘口回补/);
  assert.match(byVal.live_and_history.textContent, /当前适配器暂不支持历史逐笔\/盘口回补/);
}

// 5. External Drive sources table with pause toggle + anomaly notice + plaintext storage status
assert.match(doc.getElementById("externalSourcesBody").textContent, /fed.*宏观.*正常.*3\/5/);
assert.match(doc.getElementById("externalAnomalies").textContent, /unknown_vendor/);
const pauseBtn = doc.getElementById("externalSourcesBody").querySelector("button");
assert.equal(pauseBtn.textContent, "暂停");
pauseBtn.dispatchEvent({ type: "click" });
await flushMicrotasks();
assert.ok(calls.some((c) => c.action === "external-source-toggle" && c.args.source === "fed" && c.args.paused === true));
assert.match(doc.getElementById("storageEncryptionStatus").textContent, /明文存储.*可恢复/);

// 6. Strategy-derived read-only tradable targets view (SPY tradable, VIX reference-only)
const ttText = doc.getElementById("tradableTargetsView").textContent;
assert.match(ttText, /可交易目标（由绑定策略自动确定）：SPY \[strat_spy_vol@v2\.1\] · conId 756733 · 可委托/);
assert.match(ttText, /仅供参考行情输入（不进入交易范围）：VIX \[strat_spy_vol\]/);

// 7. Submit collectForm sends clean #310 payload without removed cross-device/hosted gates
form.dispatchEvent({ type: "submit" });
await flushMicrotasks();
const prodCall = calls.find((c) => c.action === "production");
assert.ok(prodCall, "expected production save RPC");
assert.equal(prodCall.args.value.eq_mini_mode, "live_only");
assert.equal(prodCall.args.value.eq_daily, true);
assert.equal(prodCall.args.value.eq_daily_end_mode, "fixed");
assert.equal(prodCall.args.value.eq_daily_end, "2024-12-31");
assert.equal(prodCall.args.value.eq_tick_trades_mode, "live");
assert.equal(prodCall.args.value.eq_tick_mbp1_mode, "live");
assert.equal(prodCall.args.value.theta_items.live_trades.enabled, false);
assert.equal(prodCall.args.value.theta_items.minute_greeks.enabled, true);


// A saved legacy archive has a separate migration action even when the normal fields are hidden.
const panel = doc.getElementById("historyMigrationPanel");
assert.equal(panel.hidden, true);
serverStatus.production.storage_status = {encryption:"legacy_encrypted", migration_required:true};
doc.getElementById("refresh").dispatchEvent({ type: "click" });
await flushMicrotasks();
assert.equal(panel.hidden, false);
doc.getElementById("historyMigrationTarget").value="  target-folder-new-001  ";
doc.getElementById("migrateHistory").dispatchEvent({ type: "click" });
await flushMicrotasks();
assert.deepEqual(calls.filter(c=>c.action==="migrate-history-plaintext").map(c=>c.args), [{target_primary:"target-folder-new-001"}]);
assert.equal(panel.hidden, true);
assert.match(doc.getElementById("historyMigrationResult").textContent,/已校验并切换/);
assert.match(doc.getElementById("historyMigrationResult").textContent,/配置待同步/);
console.log("PASS #310 unified catalog, 4-class progressive UI, Equity/Option/Indi/Futures, IBKR shared budget, plaintext storage, and strategy tradable targets");
