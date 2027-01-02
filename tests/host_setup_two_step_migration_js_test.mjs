// Standalone Node.js DOM regression suite for #313:
// - Step 1: Export rclone JSON (re-auth + warning), import JSON/conf, legacy common-root prompt
// - Backup & Restore 3 states: first_bind, bound_auto_backup, unlock_restore
// - Local browser interception of pasted age secret keys in public-key inputs (clears immediately, 0 requests)
// - Existing-config diff preview & explicit overwrite confirmation, derived pubkey display, takeover report
// - Section 3: Auto-discovered Strategy Library box & Research v4 Drive mapping / missing restricted scopes / restored CU echo
// - Session lock / logout cleanup of unlock tickets & previews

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
  add(...names) { for (const n of names) if (n) this.set.add(n); this._sync(); }
  remove(...names) { for (const n of names) this.set.delete(n); this._sync(); }
  toggle(name, force) {
    if (force === undefined) {
      if (this.set.has(name)) this.set.delete(name); else this.set.add(name);
    } else if (force) this.set.add(name);
    else this.set.delete(name);
    this._sync();
    return this.set.has(name);
  }
  contains(name) { return this.set.has(name); }
  _sync() { this.el.attributes.class = Array.from(this.set).join(" "); }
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
        this.attributes["data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase())] = String(value);
        return true;
      },
      deleteProperty: (target, prop) => {
        delete target[prop];
        delete this.attributes["data-" + String(prop).replace(/[A-Z]/g, (m) => "-" + m.toLowerCase())];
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
    this.files = [];
    this.open = false;
    this.returnValue = "";
    this.listeners = new Map();
    for (const [k, v] of Object.entries(attrs)) this.setAttribute(k, v);
    this.classList = new FakeClassList(this);
  }
  get id() { return this.attributes.id || ""; }
  set id(v) { this.setAttribute("id", v); }
  get name() { return this.attributes.name || ""; }
  set name(v) { this.setAttribute("name", v); }
  get className() { return this.attributes.class || ""; }
  set className(v) { this.attributes.class = String(v ?? ""); this.classList = new FakeClassList(this); }
  get type() {
    if (this.tagName === "INPUT") return (this.attributes.type || "text").toLowerCase();
    if (this.tagName === "BUTTON") return (this.attributes.type || "submit").toLowerCase();
    if (this.tagName === "SELECT") return "select-one";
    return "";
  }
  set type(v) { this.setAttribute("type", v); }
  get form() {
    let p = this.parentNode;
    while (p) { if (p.tagName === "FORM") return p; p = p.parentNode; }
    return null;
  }
  get value() {
    if (this.tagName === "SELECT") {
      if (this._value) return this._value;
      const opt = this.options[0];
      return opt ? opt.value : "";
    }
    return this._value;
  }
  set value(v) { this._value = String(v ?? ""); }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set textContent(v) { this.children = []; this._text = String(v ?? ""); }
  get options() { return this.querySelectorAll("option"); }
  get elements() {
    const controls = [];
    const walk = (n) => {
      for (const c of n.children) {
        if (["INPUT", "SELECT", "TEXTAREA", "BUTTON", "FIELDSET"].includes(c.tagName)) controls.push(c);
        walk(c);
      }
    };
    walk(this);
    controls.namedItem = (name) => {
      const matched = controls.filter((c) => c.name === name || c.id === name);
      if (!matched.length) return null;
      if (matched.length === 1) return matched[0];
      return matched;
    };
    return controls;
  }
  setAttribute(k, v) {
    const key = k.toLowerCase();
    this.attributes[key] = String(v);
    if (key === "hidden") this.hidden = true;
    else if (key === "disabled") this.disabled = true;
    else if (key === "required") this.required = true;
    else if (key === "checked") { this.checked = true; this.defaultChecked = true; }
    else if (key === "value") { this._value = String(v); this.defaultValue = String(v); }
    else if (key.startsWith("data-")) {
      const camel = key.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this._dataset[camel] = String(v);
    }
  }
  removeAttribute(k) {
    const key = k.toLowerCase();
    delete this.attributes[key];
    if (key === "hidden") this.hidden = false;
    else if (key === "disabled") this.disabled = false;
    else if (key === "required") this.required = false;
  }
  getAttribute(k) { return this.attributes[k.toLowerCase()] ?? null; }
  appendChild(c) { c.parentNode = this; this.children.push(c); return c; }
  append(...nodes) {
    for (const n of nodes) {
      if (typeof n === "string") this._text += n;
      else if (n) this.appendChild(n);
    }
  }
  replaceChildren(...nodes) { this.children = []; this._text = ""; this.append(...nodes); }
  add(opt) { this.appendChild(opt); }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter((c) => c !== this);
    this.parentNode = null;
  }
  reset() {
    for (const c of this.elements) {
      if (c.tagName === "INPUT" && (c.type === "checkbox" || c.type === "radio")) c.checked = c.defaultChecked;
      else if (c.tagName === "INPUT" || c.tagName === "TEXTAREA" || c.tagName === "SELECT") c._value = c.defaultValue;
    }
  }
  focus() {}
  showModal() { this.open = true; }
  close(val) {
    this.open = false;
    if (val !== undefined) this.returnValue = val;
    if (typeof this.onclose === "function") this.onclose();
  }
  click() {
    if (typeof this.onclick === "function") this.onclick({ target: this, currentTarget: this, preventDefault() {} });
  }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, []);
    this.listeners.get(type).push(fn);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    ev.currentTarget = this;
    const list = this.listeners.get(ev.type) || [];
    for (const fn of list) fn(ev);
    if (ev.type === "submit" && typeof this.onsubmit === "function") this.onsubmit(ev);
    if (ev.type === "click" && typeof this.onclick === "function") this.onclick(ev);
    if (ev.bubbles && this.parentNode) this.parentNode.dispatchEvent(ev);
  }
  matches(sel) {
    if (sel.startsWith("#")) return this.id === sel.slice(1);
    if (sel.startsWith(".")) return this.classList.contains(sel.slice(1));
    if (sel.startsWith("[") && sel.endsWith("]")) {
      const inner = sel.slice(1, -1);
      const [k, v] = inner.split("=");
      if (v === undefined) return k in this.attributes;
      return this.attributes[k] === v.replace(/^["']|["']$/g, "");
    }
    return this.tagName === sel.toUpperCase();
  }
  closest(sel) {
    let cur = this;
    while (cur) { if (cur.matches && cur.matches(sel)) return cur; cur = cur.parentNode; }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      for (const c of n.children) {
        if (c.matches(sel)) out.push(c);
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
    forms: [],
    visibilityState: "visible",
    listeners: new Map(),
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
      walk(doc.body);
      return found;
    },
    querySelectorAll(sel) { return doc.body.querySelectorAll(sel); },
    querySelector(sel) { return doc.body.querySelector(sel); },
    addEventListener(type, fn) {
      if (!doc.listeners.has(type)) doc.listeners.set(type, []);
      doc.listeners.get(type).push(fn);
    },
  };
  doc.body = new FakeElement("body", {}, doc);
  const voidTags = new Set(["meta", "link", "input", "br", "hr", "img", "source"]);
  const stack = [doc.body];
  const tokenRe = /<(\/?)([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g;
  let m;
  while ((m = tokenRe.exec(html))) {
    if (m[4]) {
      const txt = m[4];
      if (txt.trim()) stack[stack.length - 1]._text += txt;
      continue;
    }
    const closing = m[1] === "/";
    const tag = m[2].toLowerCase();
    if (["!doctype", "html", "head", "title", "meta", "link", "script"].includes(tag)) continue;
    if (tag === "body") continue;
    if (closing) {
      while (stack.length > 1 && stack[stack.length - 1].tagName.toLowerCase() !== tag) stack.pop();
      if (stack.length > 1) stack.pop();
      continue;
    }
    const attrs = {};
    const attrRe = /([a-zA-Z0-9_-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
    let am;
    while ((am = attrRe.exec(m[3] || ""))) {
      attrs[am[1]] = am[2] ?? am[3] ?? am[4] ?? "";
    }
    const el = new FakeElement(tag, attrs, doc);
    stack[stack.length - 1].appendChild(el);
    if (tag === "form") doc.forms.push(el);
    if (!voidTags.has(tag) && !m[3].trim().endsWith("/")) stack.push(el);
  }
  return doc;
}

class FakeFormData {
  constructor(form) {
    this._map = new Map();
    for (const el of form.elements) {
      if (!el.name || el.disabled) continue;
      if (el.type === "checkbox") {
        if (el.checked) this._map.set(el.name, el.value || "on");
      } else if (el.type === "radio") {
        if (el.checked) this._map.set(el.name, el.value);
      } else if (el.type === "file") {
        this._map.set(el.name, el.files[0] || { size: 0, async text() { return ""; } });
      } else {
        this._map.set(el.name, el.value);
      }
    }
  }
  get(k) { return this._map.get(k) ?? ""; }
  has(k) { return this._map.has(k); }
  entries() { return this._map.entries(); }
  [Symbol.iterator]() { return this._map[Symbol.iterator](); }
}

function makeBaseStatus(overrides = {}) {
  return {
    revision: "rev-init",
    drive: true,
    ibkr: false,
    theta: false,
    databento: false,
    library: false,
    manualSync: false,
    source: "replay",
    gateway: "stopped",
    mode: null,
    marketChannel: null,
    legacyMode: null,
    channelGateways: { paper: "stopped", live: "stopped" },
    channels: {
      paper: { configured: false, onboarding: { stage: "unconfigured" }, authorization: { enabled: false }, execution: { state: "blocked", reasons: [] } },
      live: { configured: false, onboarding: { stage: "unconfigured" }, authorization: { enabled: false }, execution: { state: "blocked", reasons: [] } },
    },
    localFeed: false,
    ibFeedRetired: true,
    baseSource: "replay",
    summary: null,
    signals: false,
    following: false,
    orders: false,
    auto: false,
    sdk: false,
    selected: false,
    probed: false,
    failure: "",
    production: {
      asset_sources: { option: "", indi: "", equity: "", futures: "" },
      source_profiles: {},
      theta: "off",
      theta_items: {},
      theta_effective_items: {},
      ib: false,
      ib_lines: 100,
      ib_reserve: 5,
      ibkr_shared_budget: { total_lines: 100, user_reserve: 5, effective_reserve: 5, usable_lines: 95, total_used: 0 },
      databento: false,
      eq_mini_mode: "off",
      eq_mini_end_mode: "continuous",
      eq_daily: false,
      eq_daily_end_mode: "continuous",
      eq_tick_trades_mode: "off",
      eq_tick_mbp1_mode: "off",
      budget_gib: 32,
      history_encryption: "plaintext",
      source_states: {},
      market_request_sources: { databento: false, ibkr: false, thetadata: false },
    },
    researchV4: {
      saved: false,
      enabled: false,
      effective: false,
      accepting: false,
      verified: null,
      blocked: null,
      status: "unknown",
      at: null,
      active: null,
      sessions: null,
      unsettled: null,
      meter_pending: null,
      reasons: ["unconfigured"],
      cuBudgetLimit: "120",
      lowCuThreshold: "15",
      maxConcurrentSessions: 2,
      desiredDispatchChoice: "paused",
      colabEmailConfigured: true,
      restrictedDriveReady: false,
      driveMapping: {
        development: "research/development",
        inbox: "research/inbox",
        results: "research/results",
        holdout: "research/holdout",
      },
      missingScopes: [
        "research-dev (drive.readonly)",
        "research-in (drive.readonly)",
        "research-out (drive.file)",
      ],
    },
    strategyLibrary: {
      source: "discovered",
      discoveredPath: "strategies",
      version: "entries:3",
      syncStatus: "discovered_from_drive",
      lastPullResult: "none",
      grantsTradingAuthority: false,
    },
    migration: {
      pageMode: "first_bind",
      bound: false,
      recipientFingerprint: "",
      generation: 0,
      lastCommittedRevision: "",
      lastSyncedAt: "",
      syncState: "idle",
      verificationState: "unverified",
      hasPendingSync: false,
      pendingSyncState: null,
      pendingSyncRevision: null,
      remoteProbed: false,
      remoteHasSnapshot: false,
      remoteMeta: null,
      plainRestored: null,
      legacyBinSnapshots: [],
      missingSnapshotReport: null,
      rootConfirmationRequired: false,
      rootNotice: null,
      oauthStatus: "ok",
      lastSyncError: "",
      takeoverReport: null,
    },
    ...overrides,
  };
}

function bootEnv(fetchHandler) {
  const doc = parseHtml(indexHtml);
  const requests = [];
  const downloads = [];
  const ctx = {
    document: doc,
    window: { addEventListener() {} },
    location: { pathname: "/", hash: "", replace() {}, reload() {} },
    navigator: { clipboard: { async writeText() {} } },
    FormData: FakeFormData,
    Option: function (text, value = "") {
      const o = doc.createElement("option");
      o.textContent = text;
      o.value = value;
      return o;
    },
    Blob: class { constructor(parts, opts) { this.parts = parts; this.opts = opts; } },
    URL: {
      createObjectURL(blob) { downloads.push(blob); return "blob:synthetic"; },
      revokeObjectURL() {},
    },
    AbortController,
    setTimeout,
    clearTimeout,
    setInterval: () => 0,
    clearInterval: () => {},
    confirm: () => true,
    fetch: async (url, opts) => {
      const body = JSON.parse(opts.body);
      requests.push({ url, opts, body });
      const res = await fetchHandler(body, opts);
      return {
        ok: (res.status || 200) < 400,
        status: res.status || 200,
        headers: { get: (k) => (k.toLowerCase() === "x-admin-session-expires-in" ? "3600" : "no-store") },
        async json() { return res.json; },
      };
    },
  };
  ctx.globalThis = ctx;
  ctx.self = ctx;
  vm.createContext(ctx);
  vm.runInContext(setupJs, ctx);
  vm.runInContext(researchJs, ctx);
  return { doc, ctx, requests, downloads };
}

async function flush() {
  await new Promise((r) => setTimeout(r, 20));
}

async function runTests() {
  let currentStatus = makeBaseStatus();
  const syntheticPub = "age" + "1" + "q".repeat(58);
  const syntheticPriv = ("AGE-SECRET-KEY-" + "1" + "q".repeat(58));

  let nextPreviewOverride = null;
  let nextApplyError = null;
  let expectedOverwrite = true;

  const { doc, requests, downloads } = bootEnv(async (body) => {
    if (body.action === "login") {
      return { json: { session: "sess-1", expiresIn: 3600, status: currentStatus } };
    }
    if (body.action === "list") {
      return { json: { snapshots: [], status: currentStatus } };
    }
    if (body.action === "drive-export") {
      assert.equal(body.args.key, "admin-reconfirm-secret");
      return {
        json: {
          export: { schema: "fertile-rclone-migration.v1", version: 1, remotes: { setup: { purpose: "setup" } } },
          status: currentStatus,
        },
      };
    }
    if (body.action === "age-bind") {
      currentStatus = makeBaseStatus({
        revision: "rev-bound",
        migration: {
          ...currentStatus.migration,
          pageMode: "bound_auto_backup",
          bound: true,
          recipientFingerprint: "fp-abcdef123456",
          generation: 1,
          lastCommittedRevision: "rev-001",
          lastSyncedAt: "2027-01-02T01:00:00Z",
          syncState: "active",
          verificationState: "ciphertext_verified",
        },
      });
      return { json: { migrationBind: { recipient_fingerprint: "fp-abcdef123456" }, status: currentStatus } };
    }
    if (body.action === "age-unlock-preview") {
      if (nextPreviewOverride) {
        const res = nextPreviewOverride;
        nextPreviewOverride = null;
        return res;
      }
      return {
        json: {
          preview: {
            ticket: "tkt-unlock-1",
            existing_config_present: true,
            diff: [{ field: "collection.eq_mini_end", local: "", incoming: "2025-12-31" }],
          },
          status: currentStatus,
        },
      };
    }
    if (body.action === "age-unlock-apply") {
      assert.equal(body.args.confirm_takeover_isolated, true, "age-unlock-apply MUST only be sent with explicit confirm_takeover_isolated: true");
      if (nextApplyError) {
        const errRes = nextApplyError;
        nextApplyError = null;
        return errRes;
      }
      assert.equal(body.args.confirm_overwrite, expectedOverwrite);
      currentStatus = makeBaseStatus({
        revision: "rev-unlocked",
        migration: {
          ...currentStatus.migration,
          pageMode: "bound_auto_backup",
          bound: true,
          recipientFingerprint: "fp-abcdef123456",
          syncState: "active",
          verificationState: "decrypt_restore_verified",
          takeoverReport: {
            restored: ["IBKR PAPER 通道凭据", "Colab v4 调度参数（CU 上限 120）"],
            pending_verification: ["IBKR 需核验外部身份（手机 2FA）"],
            blocked_reasons: ["实盘与模拟委托默认保持阻断"],
          },
        },
      });
      return {
        json: {
          unlock: {
            restored: true,
            derived_recipient: syntheticPub,
            takeover: currentStatus.migration.takeoverReport,
          },
          status: currentStatus,
        },
      };
    }
    if (body.action === "logout") {
      return { json: {} };
    }
    return { json: { status: currentStatus } };
  });

  // 1. Login and verify initial first_bind state, Section 3 Strategy Library & Research v4 rendering
  const authForm = doc.getElementById("auth");
  authForm.elements.namedItem("key").value = "admin-token";
  authForm.dispatchEvent({ type: "submit", preventDefault() {} });
  await flush();

  assert.equal(doc.getElementById("ageFirstBindBox").hidden, false);
  assert.equal(doc.getElementById("ageBoundBox").hidden, true);
  assert.equal(doc.getElementById("ageUnlockBox").hidden, true);
  assert.equal(doc.getElementById("exportDriveBtn").disabled, false);

  // Section 3: Strategy Library auto-discovered + trading boundary notice
  assert.match(doc.getElementById("discoveredLibraryBadge").textContent, /自动发现/);
  assert.match(doc.getElementById("discoveredLibraryDetail").textContent, /导入策略不等于授权交易/);

  // Section 3: Research Drive mapping + missing restricted scopes (business labels, no raw paths/scopes) + restored CU echo (120 / 15 / 2)
  assert.match(doc.getElementById("v4DriveMapping").textContent, /已连接研究目录.*开发快照只读/);
  assert.doesNotMatch(doc.getElementById("v4DriveMapping").textContent, /research\/development/);
  assert.equal(doc.getElementById("v4MissingScopes").hidden, false);
  assert.match(doc.getElementById("v4MissingScopes").textContent, /研究目录只读权限/);
  assert.doesNotMatch(doc.getElementById("v4MissingScopes").textContent, /drive\.readonly/);
  const v4Form = doc.getElementById("v4Form");
  assert.equal(v4Form.elements.namedItem("budget").value, "120");
  assert.equal(v4Form.elements.namedItem("threshold").value, "15");
  assert.equal(v4Form.elements.namedItem("sessions").value, "2");
  assert.equal(v4Form.elements.namedItem("drive").required, true);

  // 2. Client-side interception of age secret key pasted into public key field: clears immediately, 0 requests!
  const beforeReqs = requests.length;
  const recipInput = doc.getElementById("ageRecipientInput");
  recipInput.value = syntheticPriv;
  recipInput.dispatchEvent({ type: "input" });
  assert.equal(recipInput.value, "", "secret key must be cleared immediately in browser");
  assert.equal(doc.getElementById("ageSecretKeyAlert").hidden, false);
  assert.match(doc.getElementById("ageSecretKeyAlert").textContent, /检测到 age 私钥/);
  // Even if submitted programmatically, still intercepted with 0 network calls
  recipInput.value = syntheticPriv;
  doc.getElementById("ageBindForm").dispatchEvent({ type: "submit", preventDefault() {} });
  await flush();
  assert.equal(recipInput.value, "");
  assert.equal(requests.length, beforeReqs, "secret key must NEVER be sent to server");

  // 3. Valid public key bind transitions UI to bound_auto_backup showing fingerprint, last sync, & verified state
  recipInput.value = syntheticPub;
  doc.getElementById("ageBindForm").dispatchEvent({ type: "submit", preventDefault() {} });
  await flush();
  assert.equal(doc.getElementById("ageFirstBindBox").hidden, true);
  assert.equal(doc.getElementById("ageBoundBox").hidden, false);
  assert.equal(doc.getElementById("ageFingerprint").textContent, "fp-abcdef123456");
  assert.equal(doc.getElementById("ageSyncState").textContent, "已生效");
  assert.equal(doc.getElementById("ageVerifyState").textContent, "密文已校验");

  // 4. Export rclone JSON requires re-confirmation dialog and triggers Blob download
  const exportPromise = (async () => {
    doc.getElementById("exportDriveBtn").click();
    await flush();
    const dlg = doc.getElementById("reconfirm");
    assert.equal(dlg.open, true, "exportDriveBtn must open re-confirmation dialog");
    doc.getElementById("reconfirmForm").elements.namedItem("key").value = "admin-reconfirm-secret";
    dlg.close("confirm");
    await flush();
  })();
  await exportPromise;
  assert.ok(requests.some((r) => r.body.action === "drive-export"));
  assert.equal(downloads.length, 1);

  // 5a. Active old writer detected on status -> read-only preview banner shown and apply buttons disabled
  currentStatus = makeBaseStatus({
    revision: "rev-active-writer",
    driveFormatMigration: { state: "preview_only_old_writer_active", active_writer: { active: true, host_id: "old-prod" } },
    migration: {
      ...currentStatus.migration,
      pageMode: "unlock_restore",
      remoteProbed: true,
      remoteHasSnapshot: true,
      plainRestored: { revision: "rev-001", risk_rules_count: 2, strategy_bindings_count: 1, storage_budget: { budget_gib: 64 } },
    },
  });
  doc.getElementById("refresh").click();
  await flush();
  assert.equal(doc.getElementById("ageActiveWriterNotice").hidden, false);
  assert.match(doc.getElementById("ageActiveWriterNotice").textContent, /检测到旧生产机仍在写入，当前保持只读预览，请先停止旧机后再刷新预览/);
  assert.equal(doc.getElementById("ageUnlockSubmit").disabled, true);
  assert.equal(doc.getElementById("ageConfirmOverwriteBtn").disabled, true);

  // 5b. Switch to clean unlock_restore state (old writer stopped) -> buttons re-enabled, isolation checkbox defaults unchecked!
  currentStatus = makeBaseStatus({
    revision: "rev-target",
    driveFormatMigration: { state: "ready_direct_restore", active_writer: { active: false } },
    researchV4: { ...currentStatus.researchV4, restrictedDriveReady: true, missingScopes: [] },
    migration: {
      ...currentStatus.migration,
      pageMode: "unlock_restore",
      remoteProbed: true,
      remoteHasSnapshot: true,
      plainRestored: { revision: "rev-001", risk_rules_count: 2, strategy_bindings_count: 1, storage_budget: { budget_gib: 64 } },
      rootConfirmationRequired: true,
      rootNotice: "setup_root_config_only",
    },
  });
  doc.getElementById("refresh").click();
  await flush();
  assert.equal(doc.getElementById("ageUnlockBox").hidden, false);
  assert.equal(doc.getElementById("ageActiveWriterNotice").hidden, true);
  assert.equal(doc.getElementById("ageUnlockSubmit").disabled, false);
  assert.equal(doc.getElementById("ageConfirmOverwriteBtn").disabled, false);
  const isolatedCb = doc.getElementById("ageConfirmTakeoverIsolated");
  assert.ok(isolatedCb, "#ageConfirmTakeoverIsolated checkbox must exist");
  assert.equal(isolatedCb.checked, false, "#ageConfirmTakeoverIsolated MUST be unchecked by default");
  assert.equal(doc.getElementById("confirmCommonRootBtn").hidden, false);
  assert.match(doc.getElementById("plainRestoredSummary").textContent, /64 GiB/);
  // When restrictedDriveReady=true, v4 drive file upload becomes optional!
  assert.equal(v4Form.elements.namedItem("drive").required, false);
  assert.equal(doc.getElementById("v4MissingScopes").hidden, true);

  // 5c. Direct restore (existing_config_present: false) while unchecked -> blocked, ZERO age-unlock-apply sent!
  const idInput = doc.getElementById("ageIdentityInput");
  const applyCountBeforeDirect = requests.filter((r) => r.body.action === "age-unlock-apply").length;
  nextPreviewOverride = {
    json: {
      preview: { ticket: "tkt-direct-1", existing_config_present: false, diff: [] },
      status: currentStatus,
    },
  };
  idInput.value = syntheticPriv;
  doc.getElementById("ageUnlockForm").dispatchEvent({ type: "submit", preventDefault() {} });
  await flush();
  assert.equal(
    requests.filter((r) => r.body.action === "age-unlock-apply").length,
    applyCountBeforeDirect,
    "Unchecked #ageConfirmTakeoverIsolated MUST NOT send age-unlock-apply"
  );
  assert.match(doc.getElementById("message").textContent, /旧生产机已停止写入并完成隔离/);

  // 5c-2. Direct restore (existing_config_present: false) WITH explicit checkbox -> sends confirm_takeover_isolated: true!
  const unlockRestoreStatus = currentStatus;
  isolatedCb.checked = true;
  expectedOverwrite = false;
  nextPreviewOverride = {
    json: {
      preview: { ticket: "tkt-direct-ok", existing_config_present: false, diff: [] },
      status: currentStatus,
    },
  };
  idInput.value = syntheticPriv;
  doc.getElementById("ageUnlockForm").dispatchEvent({ type: "submit", preventDefault() {} });
  await flush();
  const directApplyReqs = requests.filter((r) => r.body.action === "age-unlock-apply");
  assert.equal(directApplyReqs.length, applyCountBeforeDirect + 1);
  assert.equal(directApplyReqs[directApplyReqs.length - 1].body.args.confirm_overwrite, false);
  assert.equal(directApplyReqs[directApplyReqs.length - 1].body.args.confirm_takeover_isolated, true);
  assert.equal(isolatedCb.checked, false, "checkbox must reset to unchecked after direct unlock completes");
  // Restore unlock_restore state for subsequent active-writer and overwrite-preview assertions
  currentStatus = unlockRestoreStatus;
  doc.getElementById("refresh").click();
  await flush();
  const applyCountAfterDirect = requests.filter((r) => r.body.action === "age-unlock-apply").length;

  // 5d. Preview reports active writer -> shows read-only notice, disables buttons, ZERO age-unlock-apply sent!
  nextPreviewOverride = {
    json: {
      preview: { ticket: "tkt-aw-1", existing_config_present: false, migration_state: "preview_only_old_writer_active" },
      status: currentStatus,
    },
  };
  isolatedCb.checked = true;
  idInput.value = syntheticPriv;
  doc.getElementById("ageUnlockForm").dispatchEvent({ type: "submit", preventDefault() {} });
  await flush();
  assert.equal(requests.filter((r) => r.body.action === "age-unlock-apply").length, applyCountAfterDirect);
  assert.equal(doc.getElementById("ageActiveWriterNotice").hidden, false);
  assert.equal(doc.getElementById("ageUnlockSubmit").disabled, true);
  assert.equal(doc.getElementById("ageConfirmOverwriteBtn").disabled, true);
  // Refresh clears active writer notice and uncheck checkbox for next test
  isolatedCb.checked = false;
  doc.getElementById("refresh").click();
  await flush();
  assert.equal(doc.getElementById("ageActiveWriterNotice").hidden, true);

  // 5e. Submit raw secret key (existing_config_present: true) -> clears input -> shows diff preview before overwriting!
  idInput.value = syntheticPriv;
  doc.getElementById("ageUnlockForm").dispatchEvent({ type: "submit", preventDefault() {} });
  await flush();
  assert.equal(idInput.value, "", "age identity input must be cleared immediately after reading");
  assert.equal(doc.getElementById("ageDiffPreviewBox").hidden, false);
  assert.match(doc.getElementById("ageDiffPreview").textContent, /2025-12-31/);

  // Clicking overwrite WITHOUT checking #ageConfirmTakeoverIsolated MUST block and NOT send age-unlock-apply!
  doc.getElementById("ageConfirmOverwriteBtn").click();
  await flush();
  assert.equal(
    requests.filter((r) => r.body.action === "age-unlock-apply").length,
    applyCountAfterDirect,
    "Unchecked overwrite confirm MUST NOT send age-unlock-apply"
  );
  assert.match(doc.getElementById("message").textContent, /旧生产机已停止写入并完成隔离/);

  // If backend rejects apply with old_writer_active_or_unconfirmed -> UI disables apply buttons & displays read-only alert
  isolatedCb.checked = true;
  nextApplyError = {
    status: 409,
    json: {
      error: "old_writer_active_or_unconfirmed",
      current_state: { migration_state: "preview_only_old_writer_active" },
    },
  };
  doc.getElementById("ageConfirmOverwriteBtn").click();
  await flush();
  assert.equal(doc.getElementById("ageActiveWriterNotice").hidden, false);
  assert.equal(doc.getElementById("ageUnlockSubmit").disabled, true);
  assert.equal(doc.getElementById("ageConfirmOverwriteBtn").disabled, true);
  assert.match(doc.getElementById("message").textContent, /旧生产机仍在写入/);
  assert.doesNotMatch(doc.getElementById("message").textContent, /old_writer_active_or_unconfirmed/);

  // After old host stops, refresh clears active-writer block -> checking #ageConfirmTakeoverIsolated & confirming overwrite succeeds!
  doc.getElementById("refresh").click();
  await flush();
  isolatedCb.checked = true;
  expectedOverwrite = true;
  doc.getElementById("ageConfirmOverwriteBtn").click();
  await flush();
  const applyReqs = requests.filter((r) => r.body.action === "age-unlock-apply");
  const lastApply = applyReqs[applyReqs.length - 1];
  assert.equal(lastApply.body.args.confirm_overwrite, true);
  assert.equal(lastApply.body.args.confirm_takeover_isolated, true);
  assert.equal(isolatedCb.checked, false, "checkbox must reset to unchecked after unlock completes");
  assert.equal(doc.getElementById("ageDiffPreviewBox").hidden, true);
  assert.equal(doc.getElementById("derivedPubkeyBox").hidden, false);
  assert.equal(doc.getElementById("derivedPubkeyValue").textContent, syntheticPub);
  assert.equal(doc.getElementById("takeoverReportBox").hidden, false);
  assert.match(doc.getElementById("takeoverRestored").textContent, /CU 上限 120/);
  assert.match(doc.getElementById("takeoverBlocked").textContent, /实盘与模拟委托默认保持阻断/);
  assert.equal(doc.getElementById("ageVerifyState").textContent, "实际解密恢复已验证");

  // 6. Logout cleans up derivedPubkeyBox, takeoverReportBox, ageDiffPreviewBox, and isolation checkbox
  isolatedCb.checked = true;
  doc.getElementById("logout").click();
  await flush();
  assert.equal(isolatedCb.checked, false);
  assert.equal(doc.getElementById("ageActiveWriterNotice").hidden, true);
  assert.equal(doc.getElementById("derivedPubkeyBox").hidden, true);
  assert.equal(doc.getElementById("takeoverReportBox").hidden, true);
  assert.equal(doc.getElementById("derivedPubkeyValue").textContent, "");

  console.log("PASS #313/#311 two-step migration UI, explicit takeover isolation confirmation, active-writer gate, diff preview, takeover report, and Section 3 Drive settings");
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
