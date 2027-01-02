"use strict";
const viaWeb = location.pathname === "/manage/production/";
const $ = (id) => document.getElementById(id);
const text = (id, value) => { $(id).textContent = value; };
const DEFAULT_SESSION_TTL_SECONDS = 3600;
const RENEW_THROTTLE_MS = 30000;
const READONLY_FORMS = new Set(["marketQuery"]);
const IGNORED_FORMS = new Set(["auth", "reconfirmForm"]);
const FORM_LABELS = {
  removeCredential: "移除凭据",
  connect: "配置盘授权",
  broker: "旧计划账户凭据",
  eqForm: "Databento API Key",
  thetaForm: "ThetaData API Key",
  smtpForm: "SMTP 邮件草稿",
  collectForm: "采集与存储",
  v4Form: "研究调度配置",
  v4Enable: "启用隔离调度",
  restore: "恢复主机配置",
  backup: "创建加密快照",
  channelProfile: "IBKR 通道凭据",
  marketChannelForm: "IBKR 参考行情通道",
  routeForm: "交易合约对照表",
  channelGrant: "通道交易授权",
  stopFence: "停止新增委托",
  libraryForm: "策略库连接",
  orderForm: "旧委托对账",
  ageBindForm: "绑定 age 公钥",
  ageRotateForm: "更换 age 公钥",
  ageUnlockForm: "解锁并恢复 age 备份"
};
let session = "", state = null, busy = false, timer, expiry, polling;
let sessionExpiresAt = 0, lastRenewAt = 0, lastActivityAt = 0, renewTimer, renewInFlight = null;
let activeSubmittingForm = null;
const dirtyForms = new Map();
const conflictedForms = new Map();
let collectBaseline = new Map();
let firstMiniDraft = null;
let marketChannelBaseline = "";
let pendingUnlockTicket = null;
const UNKNOWN_ERROR_FALLBACK = "操作未能完成，请刷新状态后重试";
const errors = {
  invalid: "请核对输入格式与必填项，未确认结果时请先刷新状态。",
  auth: "管理员密钥无效或会话已过期，请重新验证。",
  rate: "尝试次数过多，请稍后重试。",
  changed: "本机配置、快照或策略已变化，请核对差异后再提交。",
  background_poll_cannot_renew: "后台刷新不会续期管理会话。",
  gateway: "请先停止原网关，核对账户采集与未结订单。",
  drive_config: "请导入包含专用目录与有效授权令牌的 Google Drive 连接配置。",
  drive_folder: "配置盘、历史主目录、副本、策略库、研究开发/留出目录及数据交换目录须分别使用不同的专用 Google Drive 文件夹。",
  market_requests_grant: "补采和反馈需要先启用研究快照并绑定独立目录。划入新历史还需开启数据需求接收。",
  market_requests_market: "至少一个来源须启用历史归档。Databento 还需设置历史起始日与有效授权。",
  market_request: "请求不存在或已完成，请刷新进度。",
  market_defaults: "优先级应为 0 至 9，有效期应为 1 至 7 天。",
  colab: "请核对获准的 Colab 账号与研究运行环境配置。",
  production: "请检查生产机组件及采集设置。",
  archive_exists: "历史目录已有内容。请恢复原加密快照或导入旧版历史配置，勿为已有数据创建新密钥。",
  storage: "请核对缓存预算与挂载点路径，并确认服务有写入权限。",
  manual_collection: "检测到独立采集任务仍在运行。请先核对现有账本并停用旧写入端。",
  ib_contract: "请检查期货根与实际到期日格式。",
  ib_capacity: "实时清单超出行情线总额减预留，或总额与预留不合法。请减少合约或核对额度。",
  ib_history: "历史参考清单超过 100 条，请核对自动 VX 与手工合约。",
  ib_version: "当前发布缺少配套的参考行情组件，动态清单暂不可用。",
  ib_migrate: "请先保存采集设置，确认 IBKR 仅用于参考合约。",
  market_permission: "文件不符合许可范围。请核对来源、有效期和独立目标。",
  intent_pending: "等待后台读取配置盘。",
  intent_format: "清单格式无效，请确认文件为 UTF-8 编码、首行为标题且每行一个标的代码。",
  intent_revision: "无法核对修订信息。",
  intent_empty: "清单为空或缺行，已保留上次有效版本。",
  intent_duplicate: "存在同名文件、重复目录项或重复代码。",
  intent_missing: "未找到所需清单文件，请检查配置盘内的清单文件名。",
  setup_root_config_only: "当前仅绑定在旧版配置目录，清单仍可读取但无法读取数据目录；请一次性改绑共同根目录。",
  setup_root_data_only: "当前仅绑定在旧版数据目录，数据仍可导入但无法读取清单目录；请一次性改绑共同根目录。",
  setup_root_ambiguous: "配置盘根目录同时混放了清单与子目录，请核对共同根目录的分层结构。",
  intent_changed: "编辑期间清单已变化，请重新预览。",
  intent_type: "清单必须是单列 CSV 文件。",
  intent_binding: "配置目录或文件已被替换，已保留原绑定。",
  intent_digest: "清单摘要不匹配。",
  intent_size: "文件或目录清单超出大小限制。",
  intent_category: "未发现受支持的品种，请核对类别。",
  intent_quarantine: "部分品种待核验，其他有效项已应用。",
  intent_removed: "检测到删行，等待确认。旧版仍在使用。",
  intent_preview: "核对差异后可以应用。",
  intent_paused: "已回退并暂停自动切换。",
  intent_disabled: "品种清单已停用。",
  intent_evidence: "等待当期许可、合约或运行回执。",
  intent_rollback: "没有可回退的历史清单版本。",
  ib_pending: "等待确认自动 VX 清单，完成额度复核后启动。",
  license: "请核对已启用的来源、档位及许可标识。已有账本必须使用原许可。",
  password: "请使用至少 16 位的独立恢复口令。",
  drive: "云盘读写或回读校验失败，请核对 Google Drive 授权、目录和网络。",
  snapshot_size: "保存后的配置超过加密快照容量。请缩减手工名录或使用统一清单。",
  snapshot: "恢复口令不匹配、快照损坏或缺少可备份的配置。",
  unsafe: "私有文件权限或路径异常，请联系运维核对。",
  target: "请核对通道、实体别名、预检、风险限额、停单状态与已分配计划，重新执行只读检查。",
  route: "请先选定实体，核对并导入对应的交易合约对照表。",
  accounts_disabled: "未启用账户服务，请核对生产机账户配置。",
  worker_version: "当前发布缺少账户策略执行模块，暂不能启用委托。",
  worker_start: "账户执行服务未就绪，请检查执行依赖、合约许可及未决账本。",
  worker_exit: "执行服务已退出并撤回许可，请核对委托和持仓后重新检查。",
  lab: "请检查私有策略实验室配置与访问权限。",
  quote_grant: "本机交易前报价许可缺失、已变化或未获准，请核对后重新导入合约。",
  account: "请核对唯一账号和账户类型。Paper 以 DU 开头，后接英文字母或数字；Live 以 U 开头，后接数字。",
  duplicate_channel_login: "Paper 与 Live 必须使用不同的 IBKR 用户名。",
  stop_new_orders: "全局停单中，请先核查待处理委托、持仓及停单记录。",
  databento: "请核对 Databento API Key 格式。",
  smtp: "请核对 SMTP 域名、加密方式、邮箱和账号。用户名和授权码仅支持可打印 ASCII 字符。",
  smtp_wait: "每分钟最多发送一封测试邮件，请稍后再试。",
  smtp_test: "请先发送测试邮件并确认邮件中继已接受。",
  smtp_manual: "主账号配置格式异常，本页不会覆盖，请联系运维核对。",
  smtp_stop: "请先停用邮件服务，再移除主账号。",
  market_grant: "请核对产品、个人双副本许可与历史目录。启用历史回补还需填写历史起点。",
  mini_live_only: "只积累实时分钟时，请勾选 MINI 分钟线和实时订阅；不回补 SUMMARY 日线时请留空历史起点。",
  market_range: "请核对名录代码、有效日期与标的范围。实时订阅须有当前有效的标的。",
  theta: "请核对 ThetaData API Key 格式。",
  busy: "有其他操作进行中，或策略尚未停止，请先检查当前状态。",
  plan: "无法核验计划，请先同步策略并核对策略绑定及回测记录。",
  window: "当前窗口已固定其他计划，请先完成对账和窗口切换。",
  policy: "请检查已批准的限额、绑定摘要、执行依赖与未决订单。",
  rebind: "账户已更换，请核对旧账本。新计划请到「双通道与停单」和账户管理中配置。",
  sync: "拉取失败，请核对独立策略目录和授权，并确认已关闭后台同步。",
  sync_mode: "当前由后台管理策略同步或处于恢复模式，已禁用手工更改与拉取。如需切换为手工只读拉取，请联系运维调整同步设置并重启服务。",
  sdk: "执行依赖安装失败，请检查网络连接与当前发布版本后重试。",
  ib_retired: "美股与 ETF 采集请到「采集与存储」配置 Databento；旧计划仅保留供对账，请在「双通道与停单」按账户管理交易授权。",
  ib_source: "行情配置已变化，请检查只读 IBKR 行情与订阅。",
  subscriptions: "旧策略行情仅支持美股与 ETF；如需指数与期货参考行情，请在「采集与存储」配置 IBKR 只读采集。",
  grant: "请核对授权是否允许本地记录、实时显示与策略派生。",
  collector: "策略采集未启动，请检查网关登录、账户与行情授权。",
  feed: "行情转换服务已退出，请检查采集、授权、计划与分钟完整性。",
  signals: "策略信号未就绪，请确认决策心跳、预热与行情状态。",
  probe: "需先通过本次会话的只读检查，请核对网关、交易时段、账户与实时行情。",
  reconcile: "对账未确认或未找到对应账本，请人工核查券商记录。",
  pending: "原账户仍有未决订单或账本无法检查，请先用原账户完成对账，再切换账户或停用行情。",
  orders: "执行服务已停止，请核对账本及券商端委托和持仓，勿直接重发。",
  expired: "实盘委托授权已到期，请先在券商端核对订单和持仓。",
  confirm: "确认文字与当前账户类型不一致。",
  resume: "恢复信号失败，已保持停止。请核对本机配置后手动启动。",
  network: "未收到明确结果，请先刷新并对账，请勿重复提交。",
  google_oauth_client_json: "检测到的是应用客户端凭据文件，缺少用户授权令牌与目录信息。请从老机「下载当前 rclone 配置」导出连接文件，或上传已完成授权的单段 rclone.conf。",
  oauth_revoked: "Google Drive 授权已过期或被撤销，请重新导入有效 rclone 配置修复连接，无需重填业务配置。",
  drive_permission_denied: "Google Drive 目录访问权限不足，请检查共享与授权范围。",
  drive_readback_mismatch: "远端回读校验未通过，已保留上一可用版本，请重试同步。",
  age_recipient: "请填写以 age1 开头的有效 age 公钥。",
  age_secret_key_rejected: "检测到 age 私钥！已在本机拦截并清空，未发送任何请求。此处只需填写以 age1 开头的公钥，私钥请离线保管。",
  age_identity: "请填写有效的 age 私钥（支持不含注释行的单行私钥）。",
  age_decrypt_failed: "age 私钥无法解密此快照或密文已损坏，未改动第一步已恢复内容。",
  recipient_mismatch: "私钥对应的公钥指纹与该快照的可信收件人指纹不符，已阻止恢复且不会自动换钥或覆盖。",
  recipient_rotate_confirm: "更换 age 公钥须勾选单独确认并重新验证管理员身份。",
  ciphertext_corrupted: "远端加密快照损坏或摘要不符，已保留第一步已恢复内容。",
  version_incompatible: "快照版本不兼容或不受支持，已保留现有配置。",
  publisher_untrusted: "快照发布者记录未通过可信核验，已阻止替换或回退。",
  remote_conflict: "检测到并发写入冲突，已阻止覆盖远端较新版本，请核对后再处理。",
  blank_host_write_blocked: "空白机器在完成远端探测与解锁前禁止向 Drive 写入默认配置。",
  remote_snapshot_pending_unlock: "远端已存在加密备份，请先解锁并恢复，勿用新公钥覆盖旧快照。",
  overwrite_confirmation_required: "本机已有配置，请先查看差异预览并明确确认后再覆盖。",
  require_holder_unlock: "本机配置缺失或与远端修订冲突，已保留原件，请由持有人解锁核对。",
  sensitive_leak_blocked: "检测到敏感凭据或明文账号，已阻止写入明文配置。",
  remote_changed_refresh_preview: "预览后远端备份批次已更新，已拒绝应用旧预览。请刷新并重新预览最新批次后再确认恢复。",
  cross_batch_inconsistent: "远端普通配置与加密快照属于不同批次，已拒绝跨批次拼装恢复。请在旧机完成待同步发布后再重试。",
  business_ledger_unavailable: "本机业务账本损坏或不可读，已拒绝导入，请核对或修复业务账本后重试。",
  ledger_schema_incompatible: "本机业务账本结构与当前正式表不兼容，已拒绝导入，请先修复业务账本后重试。",
  ledger_unreadable: "本机业务账本不可读，已拒绝导入，请检查账本完整性后重试。",
  old_writer_active_or_unconfirmed: "检测到旧生产机仍在写入或尚未确认隔离，当前保持只读预览，请先停止旧机后再刷新预览。",
  old_writer_still_active: "检测到旧生产机仍在写入，当前保持只读预览，请先停止旧机后再刷新预览。",
  preview_only_old_writer_active: "检测到旧生产机仍在写入，当前保持只读预览，请先停止旧机后再刷新预览。",
  takeover_isolation_confirmation_required: "请先勾选确认旧生产机已停止写入并完成隔离，再执行解锁恢复。",
  takeover_confirmation_required: "请先勾选确认旧生产机已停止写入并完成隔离，再执行解锁恢复。",
  remote_changed_during_unlock: "解锁期间远端备份状态已变化，已停止应用且未写入远端，请刷新预览后重试。",
  legacy_history_tick_unsupported: "当前适配器暂不支持历史逐笔/盘口回补，历史计划仅支持分钟线与日线，请改选「关闭」或「仅实时」。",
  batch_inconsistent: "远端提交批次的对象摘要或批次号不一致，已阻止恢复以防拼装不同版本。",
  legacy_migration_required: "检测到旧版加密存储格式，请先完成版本升级迁移并通过校验后再执行后续同步。",
  migration_unlock_required: "远端已存在待接管的加密备份，请先完成解锁并恢复后再执行写入或同步，防止覆盖旧机配置。",
  drive_format_migration_blocked: "当前存在阻断条件，远端存储格式迁移已暂停；请先处理阻断项后重试。",
  drive_format_migration_failed: "远端存储格式迁移未通过回读校验，已保留原件与回退状态，请刷新状态后重试。",
  age_encrypt_failed: "加密快照生成失败，未修改远端现有备份，请刷新状态后重试。",
  research_budget: "研究算力预算上限必须大于低余额告警阈值，且并发会话数须在允许范围内。",
  missing_parent_risk_profile: "尚未设置账户风控",
  reconciliation_or_quarantine_block: "存在对账未清洁或外部持仓隔离，已阻断新增委托",
  entity_reconciliation_conflict: "实体对账存在冲突，请先核对持仓与未结委托",
  initial_funding_unverified: "初始资金尚未核验，暂不可分配或交易",
  reconcile_open_orders_required: "存在待核对的未结委托，请先完成对账",
  parent_child_dominance_violation: "子账户风控额度超出主账户风控上限，请先调整风控",
  contract_ambiguous: "合约存在多个候选无法唯一确认，已阻断该标的新增委托",
  contract_unverified: "合约尚未核验，暂不可委托",
  quote_changed: "送单前报价已变化，已取消本次委托",
  quote_changed_before_send: "送单前报价已变化，已取消本次委托",
  commission_over_reserve: "实际手续费超出预留额度，请先核对成交与资金后再重新授权",
  switch_state_changed_read_first: "策略换绑状态已变化，请刷新后重新核对",
  confirmation_mismatch: "确认信息与当前绑定不一致，请刷新后重新核对"
};
const TRACE_ID_PATTERN = /^[A-Za-z0-9._-]{4,64}$/;
function extractSafeTraceId(body, headers) {
  const candidates = [
    body?.trace_id,
    body?.traceId,
    body?.request_id,
    body?.requestId,
    headers?.get?.("X-Trace-Id"),
    headers?.get?.("X-Request-Id")
  ];
  for (const raw of candidates) {
    if (typeof raw !== "string") continue;
    const trimmed = raw.trim();
    if (TRACE_ID_PATTERN.test(trimmed) && !trimmed.includes("..")) return trimmed;
  }
  return "";
}
function isRawTechnicalCode(raw) {
  const textVal = String(raw || "").trim();
  if (!textVal) return false;
  if (/^[a-z][a-z0-9_]{2,}$/.test(textVal)) return true;
  if (/(Traceback|Error:|Exception:|\/home\/|\/var\/|\/etc\/|runtime\.env|\.service\b|\.sqlite\b|127\.0\.0\.1:\d+)/i.test(textVal)) return true;
  return false;
}
function appendTraceId(msg, traceId) {
  if (!traceId || !msg || msg.includes(traceId)) return msg;
  return msg + "（追踪编号：" + traceId + "）";
}
function formatUserError(errOrCode, fallback = UNKNOWN_ERROR_FALLBACK) {
  if (errOrCode && typeof errOrCode === "object" && errOrCode.displayMessage) {
    return appendTraceId(errOrCode.displayMessage, errOrCode.traceId || "");
  }
  const code = typeof errOrCode === "string" ? errOrCode : String(errOrCode?.message || "");
  const traceId = typeof errOrCode === "object" ? (errOrCode?.traceId || "") : "";
  if (errOrCode && typeof errOrCode === "object" && errOrCode.name === "TypeError") {
    return appendTraceId(errors.network, traceId);
  }
  const mapped = errors[code] || (typeof BLOCK_REASON_LABELS === "object" && BLOCK_REASON_LABELS[code]) || "";
  if (mapped) return appendTraceId(mapped, traceId);
  return appendTraceId(fallback, traceId);
}
function sanitizeDisplayReason(raw, fallback = "待核实") {
  if (raw === null || raw === undefined || raw === "") return fallback;
  const s = String(raw).trim();
  if (!s) return fallback;
  if (errors[s]) return errors[s];
  if (typeof BLOCK_REASON_LABELS === "object" && BLOCK_REASON_LABELS[s]) return BLOCK_REASON_LABELS[s];
  if (isRawTechnicalCode(s)) return fallback;
  return s;
}
function message(value, bad=false) {
  clearTimeout(timer);
  text("message",value);
  $("message").classList.toggle("bad",bad);
  $("message").hidden = !value;
  timer = setTimeout(() => { $("message").hidden=true; }, bad ? 14000 : 5500);
}
function parseExpiresIn(...candidates) {
  for (const raw of candidates) {
    if (raw === null || raw === undefined || raw === "") continue;
    const n = Number(raw);
    if (Number.isFinite(n) && n > 0) return Math.ceil(n);
  }
  return null;
}
function scheduleExpiry(seconds) {
  const ttl = parseExpiresIn(seconds) ?? DEFAULT_SESSION_TTL_SECONDS;
  clearTimeout(expiry);
  sessionExpiresAt = Date.now() + ttl * 1000;
  expiry = setTimeout(() => {
    if (!session) return;
    lock("auth");
  }, ttl * 1000);
}
function syncExpiryFromResponse(res, body, { isActive = false } = {}) {
  const serverSeconds = parseExpiresIn(
    res?.headers?.get?.("X-Admin-Session-Expires-In"),
    body?.expiresIn,
    body?.expires_in
  );
  if (isActive) {
    lastRenewAt = Date.now();
    scheduleExpiry(serverSeconds ?? DEFAULT_SESSION_TTL_SECONDS);
  } else if (serverSeconds !== null) {
    const nextDeadline = Date.now() + serverSeconds * 1000;
    if (!sessionExpiresAt || nextDeadline < sessionExpiresAt) {
      scheduleExpiry(serverSeconds);
    }
  }
}
async function renewSession() {
  if (!session || closingAttempt || renewInFlight) return;
  if (sessionExpiresAt && Date.now() >= sessionExpiresAt) {
    lock("auth");
    return;
  }
  const auth = session;
  const runRenew = (async () => {
    try {
      const url = viaWeb ? "/api/v1/admin/session" : "/api/session";
      const headers = viaWeb
        ? { "X-CSRF-Token": auth, "X-Fertile-User-Action": "1" }
        : { Authorization: "Bearer " + auth, "X-Fertile-User-Action": "1" };
      const res = await fetch(url, {
        method: "PUT",
        credentials: viaWeb ? "same-origin" : "omit",
        cache: "no-store",
        redirect: "error",
        headers
      });
      if (auth !== session || closingAttempt) return;
      if (res.status === 401 || (viaWeb && res.status === 403)) {
        lock("auth");
        return;
      }
      if (!res.ok) return;
      let body = null;
      try { body = await res.json(); } catch { body = null; }
      if (auth !== session || closingAttempt) return;
      if (viaWeb && typeof body?.csrf_token === "string" && body.csrf_token) {
        session = body.csrf_token;
      }
      syncExpiryFromResponse(res, body, { isActive: true });
    } catch {
      /* Next user interaction or poll will re-verify session status. */
    }
  })();
  renewInFlight = runRenew;
  try { await runRenew; } finally {
    if (renewInFlight === runRenew) renewInFlight = null;
  }
}
function noteUserActivity() {
  if (!session || closingAttempt) return;
  const now = Date.now();
  if (sessionExpiresAt && now >= sessionExpiresAt) {
    lock("auth");
    return;
  }
  lastActivityAt = now;
  const elapsed = now - lastRenewAt;
  if (elapsed >= RENEW_THROTTLE_MS) {
    clearTimeout(renewTimer);
    renewTimer = null;
    renewSession();
  } else if (!renewTimer) {
    renewTimer = setTimeout(() => {
      renewTimer = null;
      if (session && !closingAttempt && lastActivityAt > lastRenewAt) {
        renewSession();
      }
    }, RENEW_THROTTLE_MS - elapsed);
  }
}
function fieldKey(el) {
  if (!el) return "";
  if (el.type === "checkbox" && el.name === "indexes") return "indexes:" + el.value;
  return el.name || el.id || "";
}
function readControlValue(el) {
  if (el.type === "file") return el.files?.length ? Array.from(el.files, f => f.name + ":" + f.size).join("|") : "";
  if (el.type === "checkbox") return !!el.checked;
  if (el.type === "radio") return el.checked ? String(el.value ?? "") : null;
  return String(el.value ?? "");
}
function isManagedForm(form) {
  return !!(form && form.id && !IGNORED_FORMS.has(form.id));
}
function formDirtySet(form, create = false) {
  let set = dirtyForms.get(form);
  if (!set && create) {
    set = new Set();
    dirtyForms.set(form, set);
  }
  return set;
}
function isFormDirty(form) {
  const set = dirtyForms.get(form);
  return !!(set && set.size > 0);
}
function isFieldDirty(form, key) {
  const set = dirtyForms.get(form);
  return !!(set && set.has(key));
}
function defaultSelectValue(select) {
  for (const opt of select.options) {
    if (opt.defaultSelected) return opt.value;
  }
  return select.options[0]?.value ?? "";
}
const THETA_ITEM_META = {
  chain: { tier: "value", label: "期权链" },
  daily_oi: { tier: "value", label: "每日 OI" },
  minute_ohlcv: { tier: "value", label: "分钟 OHLCV" },
  historical_trade_quote: { tier: "standard", label: "历史成交与配对报价" },
  eod_greeks: { tier: "standard", label: "日终 Greeks" },
  minute_greeks: { tier: "pro", label: "分钟 Greeks" },
  live_trades: { tier: "pro", label: "实时逐笔成交", liveOnly: true }
};
const THETA_TIER_RANK = { off: 0, value: 1, standard: 2, pro: 3 };
function deriveAssetSources(cfg) {
  if (!cfg) return { option: "", indi: "", equity: "", futures: "" };
  const s = cfg.asset_sources || {};
  const indi = s.indi !== undefined ? s.indi : (cfg.ib && (cfg.ib_indi_enabled ?? true) ? "ibkr" : "");
  const futures = s.futures !== undefined ? s.futures : (cfg.ib && (cfg.ib_futures_enabled ?? true) ? "ibkr" : "");
  const option = s.option !== undefined ? s.option : (cfg.theta && cfg.theta !== "off" ? "thetadata" : "");
  const equity = s.equity !== undefined ? s.equity : (cfg.databento ? "databento" : "");
  return { option, indi, equity, futures };
}
function deriveMiniMode(cfg) {
  if (!cfg) return "off";
  if (["off", "live_only", "history_only", "live_and_history"].includes(cfg.eq_mini_mode)) return cfg.eq_mini_mode;
  if (!cfg.eq_mini) return "off";
  if (cfg.eq_mini_live_only) return "live_only";
  if (cfg.eq_live && (cfg.eq_mini_start || cfg.eq_start)) return "live_and_history";
  if (cfg.eq_live) return "live_only";
  return "history_only";
}
function deriveThetaItemChecked(cfg, itemKey) {
  const eff = cfg?.theta_effective_items?.[itemKey];
  if (eff && typeof eff.enabled === "boolean") return eff.enabled;
  const raw = cfg?.theta_items?.[itemKey];
  if (raw && typeof raw.enabled === "boolean") return raw.enabled;
  const rank = THETA_TIER_RANK[cfg?.theta || "off"] || 0;
  return rank >= THETA_TIER_RANK[THETA_ITEM_META[itemKey].tier];
}
function computeCollectBaseline(form, cfg) {
  const map = new Map();
  if (!cfg) return map;
  const sources = deriveAssetSources(cfg);
  const miniMode = deriveMiniMode(cfg);
  for (const el of form.elements) {
    const key = fieldKey(el);
    if (!key || el.type === "button" || el.type === "submit") continue;
    if (el.type === "file") map.set(key, "");
    else if (el.name === "indexes") map.set(key, !!cfg.indexes?.includes(el.value));
    else if (el.name === "ib_futures") map.set(key, (cfg.ib_futures || []).join(" "));
    else if (el.name === "location") map.set(key, cfg.external ? "keep" : "");
    else if (el.name === "asset_source_option") map.set(key, sources.option);
    else if (el.name === "asset_source_indi") map.set(key, sources.indi);
    else if (el.name === "asset_source_equity") map.set(key, sources.equity);
    else if (el.name === "asset_source_futures") map.set(key, sources.futures);
    else if (el.name === "eq_mini_mode") map.set(key, miniMode);
    else if (el.name === "eq_mini_start") map.set(key, String(cfg.eq_mini_start || (miniMode !== "live_only" ? cfg.eq_start : "") || ""));
    else if (el.name === "eq_daily_start") map.set(key, String(cfg.eq_daily_start || (cfg.eq_daily ? cfg.eq_start : "") || ""));
    else if (el.name === "eq_tick_mbp1_mode") map.set(key, String(cfg.eq_tick_mbp1_mode || (cfg.eq_l1 ? "live" : "off")));
    else if (el.name === "eq_tick_trades_mode") map.set(key, String(cfg.eq_tick_trades_mode || "off"));
    else if (el.name === "ib_indi_start") map.set(key, String(cfg.ib_indi_history_start || ""));
    else if (el.name === "ib_indi_end") map.set(key, String(cfg.ib_indi_history_end || ""));
    else if (el.name === "ib_futures_start") map.set(key, String(cfg.ib_futures_history_start || ""));
    else if (el.name === "ib_futures_end") map.set(key, String(cfg.ib_futures_history_end || ""));
    else if (el.name.startsWith("theta_item_")) {
      const itemKey = el.name.slice("theta_item_".length);
      map.set(key, deriveThetaItemChecked(cfg, itemKey));
    } else if (Object.hasOwn(cfg, el.name)) {
      map.set(key, el.type === "checkbox" ? !!cfg[el.name] : String(cfg[el.name] ?? ""));
    } else {
      map.set(key, el.type === "checkbox" ? !!el.defaultChecked : String(el.defaultValue ?? ""));
    }
  }
  return map;
}
function renderConflictBanner() {
  const banner = $("conflictBanner");
  if (!banner) return;
  if (!conflictedForms.size) {
    banner.hidden = true;
    text("conflictDetail", "");
    return;
  }
  const names = Array.from(conflictedForms.keys(), f => "「" + (FORM_LABELS[f.id] || f.id) + "」");
  text("conflictDetail",
    names.join("、") + "存在未提交修改，且本机配置已被其他会话更新。" +
    "已保留本地输入并阻止静默覆盖；请核对后选择放弃本地修改加载最新配置，或确认以当前输入覆盖保存。");
  banner.hidden = false;
}
function syncFormDirty(form) {
  if (!isManagedForm(form)) return;
  const set = formDirtySet(form, true);
  set.clear();
  if (form.id === "collectForm") {
    for (const el of form.elements) {
      const key = fieldKey(el);
      if (!key || el.type === "button" || el.type === "submit") continue;
      const current = readControlValue(el);
      const base = collectBaseline.has(key)
        ? collectBaseline.get(key)
        : (el.type === "checkbox" ? !!el.defaultChecked : "");
      if (current !== base) set.add(key);
    }
  } else if (form.id === "marketChannelForm") {
    const picked = selectedMarketRadio(form);
    if (picked !== marketChannelBaseline) set.add("marketChannel");
  } else {
    const radios = new Map();
    for (const el of form.elements) {
      const key = fieldKey(el);
      if (!key || el.type === "button" || el.type === "submit") continue;
      if (el.type === "file") {
        if (el.files && el.files.length > 0) set.add(key);
      } else if (el.type === "checkbox") {
        if (el.checked !== el.defaultChecked) set.add(key);
      } else if (el.type === "radio") {
        if (!radios.has(key)) radios.set(key, []);
        radios.get(key).push(el);
      } else if (el.tagName === "SELECT") {
        if (el.value !== defaultSelectValue(el)) set.add(key);
      } else if ((el.value ?? "") !== (el.defaultValue ?? "")) {
        set.add(key);
      }
    }
    for (const [key, group] of radios) {
      if (group.some(el => el.checked !== el.defaultChecked)) set.add(key);
    }
  }
  if (set.size === 0) {
    dirtyForms.delete(form);
    conflictedForms.delete(form);
    renderConflictBanner();
  }
}
function clearFormState(form, { reset = true } = {}) {
  if (!form) return;
  if (reset) {
    const keepTakeoverChecked = form.id === "ageUnlockForm" && !!pendingUnlockTicket && !!$("ageConfirmTakeoverIsolated")?.checked;
    form.reset();
    for (const el of form.elements) {
      if (el.type === "password" || el.type === "file") el.value = "";
    }
    if (keepTakeoverChecked && $("ageConfirmTakeoverIsolated")) {
      $("ageConfirmTakeoverIsolated").checked = true;
    }
  }
  dirtyForms.delete(form);
  conflictedForms.delete(form);
  if (form.id === "stopFence") updateFenceFields();
  renderConflictBanner();
}
function markConflictedDirtyForms(serverRevision) {
  let marked = false;
  for (const [form, set] of dirtyForms) {
    if (!set.size || READONLY_FORMS.has(form.id)) continue;
    conflictedForms.set(form, { serverRevision });
    marked = true;
  }
  renderConflictBanner();
  return marked;
}
function guardConflict(form) {
  if (form && conflictedForms.has(form)) {
    renderConflictBanner();
    message("检测到其他会话修改了配置，已阻止静默覆盖。请先选择放弃本地修改或确认以当前输入覆盖保存。", true);
    return true;
  }
  return false;
}
function panel(id) {
  for (const button of document.querySelectorAll("[data-tab]")) {
    const selected = button.dataset.tab === id;
    button.setAttribute("aria-pressed",String(selected));
    $(button.dataset.tab).hidden = !selected;
  }
  message("");
  if (session) noteUserActivity();
}
const COLLECT_FIELD_LABELS = {
  asset_source_option: "Option 数据源",
  asset_source_indi: "Indi 数据源",
  asset_source_equity: "Equity 数据源",
  asset_source_futures: "Futures 数据源",
  databento: "启用 Databento",
  databento_license: "Databento 许可标识",
  eq_mini_mode: "MINI 分钟线采集模式",
  eq_mini_start: "MINI 历史起点",
  eq_mini_end_mode: "MINI 历史截止方式",
  eq_mini_end: "MINI 历史截止日",
  eq_daily: "启用 SUMMARY 日线",
  eq_daily_start: "SUMMARY 历史起点",
  eq_daily_end_mode: "SUMMARY 历史截止方式",
  eq_daily_end: "SUMMARY 历史截止日",
  eq_tick_trades_mode: "逐笔成交（Trades）",
  eq_tick_mbp1_mode: "事件级一档盘口（MBP-1）",
  eq_start: "历史起点",
  ib: "启用 IBKR 只读行情采集",
  ib_indi_live: "指数实时行情",
  ib_indi_history: "指数 1 分钟历史回补",
  ib_indi_start: "指数历史起点",
  ib_indi_end: "指数历史截止日",
  ib_futures_live: "期货实时行情",
  ib_futures_history: "期货 1 分钟历史回补",
  ib_futures_start: "期货历史起点",
  ib_futures_end: "期货历史截止日",
  indexes: "迁移前的指数范围",
  vx: "CFE Enhanced · VX 标准月",
  ib_lines: "总行情线",
  ib_reserve: "其他客户端预留",
  theta: "已购 ThetaData Options 档位",
  theta_history_start: "ThetaData 历史回补起点",
  theta_history_end: "ThetaData 历史回补截止日",
  budget_gib: "可回收磁盘缓存预算（GiB）",
  cache: "挂载点",
  archive_ib: "IBKR 行情和名录归档",
  archive_theta: "ThetaData 逐笔、期权链和研究明细归档",
  primary: "历史主目录",
  backup: "历史副本目录",
  legacyHistory: "原历史配置",
  macro_source: "宏观来源标识",
  macro_license: "宏观归档许可标识",
  macro_until: "宏观许可有效至（UTC）",
  news_text: "许可允许同时保留新闻正文",
  research_snapshot: "启用增量 Drive 研究数据快照",
  research_dev: "研究开发目录",
  research_holdout: "独立留出目录",
  market_requests_enabled: "接收请求，优先补采缺少的交易日",
  market_requests_priority: "默认优先级",
  market_requests_ttl_days: "默认有效期（天）",
  market_requests_new_history: "允许将历史缺口划入开发区",
  market_requests_feedback: "将研究反馈与补采进度导入策略实验室",
  market_requests_in: "数据请求目录",
  market_requests_out: "补采回执目录",
  ib_license: "IBKR 许可标识",
  theta_license: "ThetaData 许可标识",
  drive_colab_enabled: "旧版研究调度"
};
const MIGRATION_FIELD_LABELS = {
  cu_budget_limit: "研究 CU 预算上限",
  low_cu_threshold: "研究低余额阈值",
  max_concurrent_sessions: "研究并发上限",
  colab_email: "获准的 Colab 账号",
  market_channel: "IBKR 参考行情通道",
  databento_api_key: "Databento API Key",
  theta_api_key: "ThetaData API Key",
  smtp_draft: "SMTP 邮件草稿",
  ibkr_paper: "IBKR Paper 通道凭据",
  ibkr_live: "IBKR Live 通道凭据",
  "production.eq_mini_end": "MINI 历史截止日",
  "production.eq_mini_start": "MINI 历史起点",
  "production.eq_daily_end": "SUMMARY 历史截止日",
  "production.eq_daily_start": "SUMMARY 历史起点",
  "production.budget_gib": "可回收磁盘缓存预算（GiB）",
  "production.theta": "ThetaData Options 档位",
  "research.cu_budget_limit": "研究 CU 预算上限",
  "research.low_cu_threshold": "研究低余额阈值",
  "research.max_concurrent_sessions": "研究并发上限"
};
function formatFieldLabel(field, fallback = "配置项") {
  const key = String(field || "").trim();
  if (!key) return fallback;
  if (MIGRATION_FIELD_LABELS[key]) return MIGRATION_FIELD_LABELS[key];
  if (COLLECT_FIELD_LABELS[key]) return COLLECT_FIELD_LABELS[key];
  const tail = key.includes(".") ? key.split(".").pop() : key;
  if (MIGRATION_FIELD_LABELS[tail]) return MIGRATION_FIELD_LABELS[tail];
  if (COLLECT_FIELD_LABELS[tail]) return COLLECT_FIELD_LABELS[tail];
  return isRawTechnicalCode(key) || /^[a-z0-9_.-]+$/i.test(key) ? fallback : key;
}
function makeFormError(code, details = [], currentState = null) {
  const err = new Error(code);
  err.details = details;
  err.fields = details.map(item => item.field).filter(Boolean);
  if (currentState) err.currentState = currentState;
  return err;
}
function clearCollectFieldError(el) {
  if (!el) return;
  el.classList?.remove?.("fieldInvalid");
  el.removeAttribute?.("aria-invalid");
  const parentLabel = el.closest?.("label");
  if (parentLabel) parentLabel.classList?.remove?.("fieldInvalid");
}
function clearCollectErrors(form) {
  if (form) {
    for (const el of form.elements) clearCollectFieldError(el);
  }
  const box = $("collectError");
  if (box) box.hidden = true;
  const list = $("collectErrorFields");
  if (list) list.replaceChildren();
  if ($("collectErrorRunning")) text("collectErrorRunning", "");
}
function renderCollectPausedHint(form, cfg) {
  const box = $("collectPausedHint");
  if (!box || !form) return;
  const checked = (name) => !!form.elements.namedItem(name)?.checked;
  const val = (name, fallback = "") => form.elements.namedItem(name)?.value ?? fallback;
  const thetaOff = val("asset_source_option") === "" || val("theta", cfg?.theta ?? "off") === "off";
  const ibOff = !checked("ib") && val("asset_source_indi") === "" && val("asset_source_futures") === "";
  const eqOff = !checked("databento") && val("asset_source_equity") === "";
  const hints = [];
  if (thetaOff && checked("archive_theta")) {
    hints.push(
      cfg?.theta === "off"
        ? "ThetaData 当前已停用：其归档与依赖任务已暂停，原有归档选项、凭据、清单和历史数据已保留，重新选择档位即可沿用。"
        : "ThetaData 已设为「不采集」：保存后将暂停其归档与依赖任务，并保留原有归档选项、凭据、清单和历史数据，无需手动取消下方勾选。"
    );
  }
  if (ibOff && checked("archive_ib")) {
    hints.push(
      cfg && !cfg.ib
        ? "IBKR 当前已停用：其归档与依赖任务已暂停，原有归档选项、凭据、清单和历史数据已保留，重新勾选启用即可沿用。"
        : "IBKR 已设为停用：保存后将暂停其归档与依赖任务，并保留原有归档选项、凭据、清单和历史数据，无需手动取消下方勾选。"
    );
  }
  if (eqOff && cfg?.databento) {
    hints.push("Databento 已设为停用：保存后将暂停美股与 ETF 采集，并保留原有参数、凭据、统一名录和历史数据，重新选择数据源即可找回原参数。");
  }
  box.textContent = hints.join(" ");
  box.hidden = !hints.length;
}
function formatRunningStateSummary(currentState, fallbackCfg) {
  const stateLabels = {
    running: "运行中", starting: "启动中", waiting: "等待", retrying: "重试中",
    recovering: "恢复中", unconfigured: "未启动", offline: "离线", attention: "需检查",
    version: "版本未支持", scope_changed: "名录超出范围", configured: "已启用", unknown: "已启用"
  };
  let active = [];
  if (Array.isArray(currentState?.active_sources)) {
    active = currentState.active_sources.map(src =>
      src.label + "（" + (stateLabels[src.state] || "已启用") + (src.archiving ? "，归档开启" : "") + "）"
    );
  } else if (fallbackCfg) {
    if (fallbackCfg.databento) active.push("Databento 美股与 ETF（" + (stateLabels[fallbackCfg.source_states?.databento] || "已启用") + "）");
    if (fallbackCfg.ib) active.push("IBKR 参考行情（" + (stateLabels[fallbackCfg.source_states?.ib] || "已启用") + (fallbackCfg.archive_ib ? "，归档开启" : "") + "）");
    if (fallbackCfg.theta && fallbackCfg.theta !== "off") active.push("ThetaData 期权（" + fallbackCfg.theta + "，" + (stateLabels[fallbackCfg.source_states?.theta] || "已启用") + (fallbackCfg.archive_theta ? "，归档开启" : "") + "）");
    if (fallbackCfg.macro_source) active.push("宏观、日历和新闻（已启用，归档开启）");
  }
  return active.length
    ? "服务端当前仍按原配置运行：" + active.join("、") + "。本次修改未保存，已保留你的未提交编辑，修正上述字段后可重新提交。"
    : "服务端当前运行状态：全部采集来源均未启用。本次修改未保存，已保留你的未提交编辑，修正上述字段后可重新提交。";
}
function renderCollectError(form, err) {
  clearCollectErrors(form);
  const box = $("collectError");
  const list = $("collectErrorFields");
  if (!box || !list) return;
  const fallbackReason = errors[err?.message] || UNKNOWN_ERROR_FALLBACK;
  const rawDetails = Array.isArray(err?.details) && err.details.length
    ? err.details
    : Array.isArray(err?.fields) && err.fields.length
      ? err.fields.map(field => ({ field, label: formatFieldLabel(field), reason: fallbackReason }))
      : [{ field: "", label: "配置校验", reason: fallbackReason }];
  let firstControl = null;
  const fieldLabels = [];
  for (const item of rawDetails) {
    const label = (item.label && !isRawTechnicalCode(item.label) ? item.label : "") || formatFieldLabel(item.field);
    if (item.field) fieldLabels.push(label);
    const reasonText = sanitizeDisplayReason(item.reason, fallbackReason);
    const sugText = item.suggestion ? sanitizeDisplayReason(item.suggestion, "") : "";
    const li = document.createElement("li");
    li.textContent = label + "：" + [reasonText, sugText].filter(Boolean).join(" ");
    list.append(li);
    if (item.field && form) {
      for (const el of form.elements) {
        if (el.name === item.field || el.id === item.field) {
          el.classList?.add?.("fieldInvalid");
          el.setAttribute?.("aria-invalid", "true");
          const parentLabel = el.closest?.("label");
          if (parentLabel) parentLabel.classList?.add?.("fieldInvalid");
          if (!firstControl) firstControl = el;
        }
      }
    }
  }
  const runningText = formatRunningStateSummary(err?.currentState, state?.production);
  text("collectErrorTitle", fieldLabels.length
    ? "保存失败：本次修改未生效，请检查字段 " + fieldLabels.map(name => "「" + name + "」").join("、")
    : "保存失败：本次修改未生效");
  text("collectErrorRunning", runningText);
  box.hidden = false;
  if (firstControl) {
    firstControl.scrollIntoView?.({ block: "center", behavior: "smooth" });
    firstControl.focus?.();
  }
  if (err && typeof err === "object") {
    const first = rawDetails[0];
    const firstLabel = (first?.label && !isRawTechnicalCode(first.label) ? first.label : "") || formatFieldLabel(first?.field);
    const firstReason = sanitizeDisplayReason(first?.reason, fallbackReason);
    const lead = first?.field
      ? "保存失败（" + firstLabel + "）：" + firstReason
      : fallbackReason;
    err.displayMessage = appendTraceId(lead + " 原配置仍在运行，已保留未提交编辑。", err.traceId || "");
  }
}
function clearConsole() {
  polling?.abort();
  clearTimeout(expiry);
  clearTimeout(renewTimer);
  expiry = null; renewTimer = null; renewInFlight = null;
  sessionExpiresAt = 0; lastRenewAt = 0; lastActivityAt = 0;
  activeSubmittingForm = null;
  session=""; state=null;
  dirtyForms.clear();
  conflictedForms.clear();
  collectBaseline = new Map();
  firstMiniDraft = null;
  marketChannelBaseline = "";
  renderConflictBanner();
  clearCollectErrors($("collectForm"));
  if ($("collectPausedHint")) {
    $("collectPausedHint").textContent = "";
    $("collectPausedHint").hidden = true;
  }
  if ($("sourceSwitchPreview")) {
    $("sourceSwitchPreview").textContent = "";
    $("sourceSwitchPreview").hidden = true;
  }
  globalThis.renderResearch?.(null);
  delete $("collectForm").dataset.revision;
  if ($("marketQuery")) delete $("marketQuery").dataset.datesInitialized;
  text("ibReport","");
  text("ibUsage","");
  for (const id of ["ibCollectSource","ibCollectStates","marketChannelPending","marketChannelReason",
    "marketPaperStatus","marketLiveStatus","permissionStatus","intentReceipts","intentDiff","intentStatus","intentCoverage",
    "contractStatus","workerVersion","oldScope","directoryStatus","macroImportStatus","driveLayoutNotice","activeCatalogView",
    "previewCatalogView","trackDriveSync","trackCatalogEffective","trackMarketCollection","trackSubscriptionReceipt",
    "equityCatalogSummary","equityCatalogDetail","equityPlanPreview","ibSharedBudgetDetail",
    "ibIndiStatusList","ibFuturesContracts","storageEncryptionStatus","storageCacheBudgetSummary",
    "tradableTargetsView","marketDefaultDayNote","databentoStatus",
    "assetOptionCatalogSummary","assetIndiCatalogSummary","assetFuturesCatalogSummary","thetaFocusCoverage",
    "externalAnomalies"]) {
    if ($(id)) text(id,"");
  }
  if ($("historySources")) $("historySources").replaceChildren();
  if ($("historyExtraSources")) {
    $("historyExtraSources").replaceChildren();
    $("historyExtraSources").hidden = true;
  }
  if ($("storageSourceSyncBody")) $("storageSourceSyncBody").replaceChildren();
  if ($("previewCatalogPanel")) $("previewCatalogPanel").hidden = true;
  $("initialIndexes").replaceChildren();
  delete $("initialIndexes").dataset.options;
  for (const form of document.forms) {
    form.reset();
    for (const el of form.elements) {
      if (el.type === "password" || el.type === "file") el.value = "";
    }
  }
  $("snapshots").replaceChildren(new Option("请先连接配置盘",""));
  for(const id of ["target","planDigest","risk"]) text(id,"");
  $("login").hidden=false;
  $("logout").hidden=$("console").hidden=true;
  $("marketResult").replaceChildren();
  text("sourceStates","");
  updateFenceFields();
  text("fenceReport","");
  for(const id of ["channelBindings","routeInfo","paperChannel","liveChannel","paperProgress","liveProgress","channelHelp","orderAlert",
    "paperAuthState","paperExecState","paperBlockReasons","liveAuthState","liveExecState","liveBlockReasons",
    "selectedAuthState","selectedExecState","selectedBlockReasons","derivedPubkeyValue","ageDiffPreview"]) {
    if($(id)) text(id,"");
  }
  pendingUnlockTicket=null;
  if($("ageConfirmTakeoverIsolated")) $("ageConfirmTakeoverIsolated").checked=false;
  for(const id of ["ageDiffPreviewBox","derivedPubkeyBox","ageSecretKeyAlert","takeoverReportBox","ageActiveWriterNotice"]) {
    if($(id)) $(id).hidden=true;
  }
  if($("ageActiveWriterNotice")) text("ageActiveWriterNotice","");
  if($("ageUnlockSubmit")) $("ageUnlockSubmit").disabled=false;
  if($("ageConfirmOverwriteBtn")) $("ageConfirmOverwriteBtn").disabled=false;
  $("channelTarget").replaceChildren();
  delete $("channelTarget").dataset.options;
  panel("connections");
  if(viaWeb) {
    $("login").hidden=true;
    $("reconfirm").close();
  } else $("auth").elements.namedItem("key").focus();
}
function lock(reason = "") {
  if ($("historyMigrationTarget")) $("historyMigrationTarget").value="";
  if ($("historyMigrationPanel")) $("historyMigrationPanel").hidden=true;
  if ($("historyMigrationResult")) text("historyMigrationResult","");
  clearConsole();
  if(viaWeb) location.replace("/");
  else if(reason === "auth") message(errors.auth, true);
}

// Match the Web application's logout protocol. Never persist the session or
// send its CSRF token to another tab. A lost DELETE needs an explicit retry.
const interrupted="fertile.logout.pending";
const logoutBus=viaWeb && window.BroadcastChannel ? new BroadcastChannel("fertile.admin.logout") : null;
let closingAttempt, logoutDeadline;
function signOutState(attempt,status,notify=false) {
  if(status==="pending") {
    closingAttempt=attempt;
    clearTimeout(logoutDeadline);
    clearConsole();
    if(!notify) logoutDeadline=setTimeout(()=>signOutState(attempt,"failed"),10000);
  } else {
    if(attempt!==closingAttempt) return;
    clearTimeout(logoutDeadline);
  }
  try {
    if(status==="closed") sessionStorage.removeItem(interrupted);
    else sessionStorage.setItem(interrupted,"1");
  } catch { /* A blocked storage API must not prevent clearing the page. */ }
  if(notify) logoutBus?.postMessage({attempt,status});
  if(status!=="pending") location.replace("/");
}
if(logoutBus) logoutBus.onmessage=({data})=>{
  if(typeof data?.attempt==="string" && ["pending","closed","failed"].includes(data.status))
    signOutState(data.attempt,data.status);
};
async function webLogout() {
  if(!session) return;
  const token=session;
  const attempt=crypto.getRandomValues(new Uint32Array(4)).join("-");
  signOutState(attempt,"pending",true);
  try {
    const options={credentials:"same-origin",cache:"no-store",redirect:"error",signal:AbortSignal.timeout(10000)};
    const res=await fetch("/api/v1/admin/session",{...options,method:"DELETE",headers:{"X-CSRF-Token":token}});
    if(!res.ok && res.status!==401) throw new Error("network");
    const check=await fetch("/api/v1/me/capabilities",options);
    if(!check.ok || (await check.json()).subject!=="anonymous") throw new Error("network");
    signOutState(attempt,"closed",true);
  } catch { signOutState(attempt,"failed",true); }
}
function setStateBadge(el, label, tone = "neutral") {
  if (!el) return;
  el.textContent = label;
  el.classList?.remove?.("ok", "warn", "bad", "info");
  if (tone && tone !== "neutral") el.classList?.add?.(tone);
}
function makeStateSpan(label, tone = "neutral") {
  const span = document.createElement("span");
  span.className = "state" + (tone && tone !== "neutral" ? " " + tone : "");
  span.textContent = label;
  return span;
}
function formatTimestampWithZone(value) {
  if (value === null || value === undefined || value === "") return "";
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value.trim())) {
    return value.trim() + "（America/New_York）";
  }
  const ms = typeof value === "number" ? (value > 1e12 ? value : value * 1000) : Date.parse(String(value));
  if (!Number.isFinite(ms)) return "";
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, "0");
  return (
    d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + " " +
    pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds()) + " UTC"
  );
}
function isoUtcDate(y, m, d) {
  const pad = (n) => String(n).padStart(2, "0");
  return y + "-" + pad(m) + "-" + pad(d);
}
function shiftIsoDate(iso, deltaDays) {
  const [y, m, d] = iso.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  return isoUtcDate(dt.getUTCFullYear(), dt.getUTCMonth() + 1, dt.getUTCDate());
}
function weekdayOfIso(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d)).getUTCDay(); // 0=Sun..6=Sat
}
function observedNyseHoliday(y, m, d) {
  const iso = isoUtcDate(y, m, d);
  const wd = weekdayOfIso(iso);
  if (wd === 6) return shiftIsoDate(iso, -1);
  if (wd === 0) return shiftIsoDate(iso, 1);
  return iso;
}
function nthWeekdayIso(y, m, targetDow, nth) {
  const first = isoUtcDate(y, m, 1);
  const offset = (targetDow - weekdayOfIso(first) + 7) % 7;
  return shiftIsoDate(first, offset + (nth - 1) * 7);
}
function lastWeekdayIso(y, m, targetDow) {
  const nextFirst = m === 12 ? isoUtcDate(y + 1, 1, 1) : isoUtcDate(y, m + 1, 1);
  const last = shiftIsoDate(nextFirst, -1);
  const offset = (weekdayOfIso(last) - targetDow + 7) % 7;
  return shiftIsoDate(last, -offset);
}
function goodFridayIso(year) {
  const a = year % 19;
  const b = Math.floor(year / 100);
  const c = year % 100;
  const d = Math.floor(b / 4);
  const e = b % 4;
  const f = Math.floor((b + 8) / 25);
  const g = Math.floor((b - f + 1) / 3);
  const h = (19 * a + b - d - g + 15) % 30;
  const i = Math.floor(c / 4);
  const k = c % 4;
  const el = (32 + 2 * e + 2 * i - h - k) % 7;
  const m = Math.floor((a + 11 * h + 22 * el) / 451);
  const month = Math.floor((h + el - 7 * m + 114) / 31);
  const dayNum = ((h + el - 7 * m + 114) % 31) + 1;
  return shiftIsoDate(isoUtcDate(year, month, dayNum), -2);
}
function nyseHolidaySet(year) {
  const set = new Set([
    observedNyseHoliday(year, 1, 1),
    nthWeekdayIso(year, 1, 1, 3),
    nthWeekdayIso(year, 2, 1, 3),
    goodFridayIso(year),
    lastWeekdayIso(year, 5, 1),
    observedNyseHoliday(year, 7, 4),
    nthWeekdayIso(year, 9, 1, 1),
    nthWeekdayIso(year, 11, 4, 4),
    observedNyseHoliday(year, 12, 25)
  ]);
  if (year >= 2022) set.add(observedNyseHoliday(year, 6, 19));
  const nextNy = observedNyseHoliday(year + 1, 1, 1);
  if (nextNy.startsWith(String(year) + "-")) set.add(nextNy);
  return set;
}
function isUsTradingDayIso(iso) {
  const wd = weekdayOfIso(iso);
  if (wd === 0 || wd === 6) return false;
  const year = Number(iso.slice(0, 4));
  return !nyseHolidaySet(year).has(iso);
}
function previousUsTradingDayIso(iso) {
  let cur = shiftIsoDate(iso, -1);
  while (!isUsTradingDayIso(cur)) cur = shiftIsoDate(cur, -1);
  return cur;
}
function computeLastCompletedTradingDay(nowDate = new Date()) {
  const parts = Object.fromEntries(
    new Intl.DateTimeFormat("en-US", {
      timeZone: "America/New_York",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23"
    }).formatToParts(nowDate).map(p => [p.type, p.value])
  );
  const nyDate = parts.year + "-" + parts.month + "-" + parts.day;
  const hour = Number(parts.hour);
  const minute = Number(parts.minute);
  const nyTime = parts.hour + ":" + parts.minute;
  const wd = weekdayOfIso(nyDate);
  const holidays = nyseHolidaySet(Number(parts.year));
  let dayVal, reasonCode, marketClosed, reason;
  if (wd === 0 || wd === 6) {
    dayVal = previousUsTradingDayIso(nyDate);
    reasonCode = "weekend";
    marketClosed = true;
    reason = "当前为美股周末休市（美东 " + nyDate + " " + nyTime + "），默认起止日期已自动选择上一个已结束交易日 " + dayVal + "（America/New_York）。";
  } else if (holidays.has(nyDate)) {
    dayVal = previousUsTradingDayIso(nyDate);
    reasonCode = "holiday";
    marketClosed = true;
    reason = "今日为美股休市日（美东 " + nyDate + "），默认起止日期已自动选择上一个已结束交易日 " + dayVal + "（America/New_York）。";
  } else if (hour < 9 || (hour === 9 && minute < 30)) {
    dayVal = previousUsTradingDayIso(nyDate);
    reasonCode = "pre_market";
    marketClosed = true;
    reason = "美股当日盘前尚未开盘（美东 " + nyTime + "，16:00 收盘），默认起止日期已自动回退至上一个已结束交易日 " + dayVal + "（America/New_York）。";
  } else if (hour < 16) {
    dayVal = previousUsTradingDayIso(nyDate);
    reasonCode = "intraday";
    marketClosed = true;
    reason = "美股当日盘中尚未收盘（美东 " + nyTime + "，16:00 收盘），默认起止日期已自动回退至上一个已结束交易日 " + dayVal + "（America/New_York）。";
  } else {
    dayVal = nyDate;
    reasonCode = "completed_today";
    marketClosed = false;
    reason = "今日美股常规时段已收盘（美东 " + nyTime + "），默认选择最近已结束交易日 " + dayVal + "（America/New_York）。";
  }
  return { day: dayVal, ny_date: nyDate, ny_time: nyTime, timezone: "America/New_York", market_closed: marketClosed, reason_code: reasonCode, reason };
}
function resolveDefaultQueryWindow(cfg) {
  const srv = cfg?.default_query_window;
  if (srv && typeof srv.day === "string" && /^\d{4}-\d{2}-\d{2}$/.test(srv.day)) {
    return srv;
  }
  return computeLastCompletedTradingDay(new Date());
}
function syncMarketQueryDefaults(cfg, { force = false } = {}) {
  const form = $("marketQuery");
  if (!form) return;
  const win = resolveDefaultQueryWindow(cfg);
  if ($("marketDefaultDayNote")) text("marketDefaultDayNote", win.reason || "");
  const alreadyInit = form.dataset.datesInitialized === "1";
  for (const name of ["start", "end"]) {
    const input = form.elements.namedItem(name);
    if (!input) continue;
    input.defaultValue = win.day;
    if (force) {
      input.value = win.day;
    } else if (!alreadyInit && !input.value && !isFieldDirty(form, fieldKey(input)) && input !== document.activeElement) {
      input.value = win.day;
    }
  }
  form.dataset.datesInitialized = "1";
}
function classifyGapStateClient(item) {
  if (item?.gap_state && ["no_local_record", "remote_unverified", "confirmed_gap"].includes(item.gap_state)) {
    return item.gap_state;
  }
  const r = item?.reason || "";
  if (["confirmed_live", "observed", "observed_only", "archived", "published", "no_trade", "settled_sparse", "quiet_days"].includes(r)) {
    return "remote_unverified";
  }
  if (r === "delayed" || (r === "missing" && !!item?.latest)) {
    return "confirmed_gap";
  }
  return "no_local_record";
}
function focusSectionTarget(tabId, containerId, focusControlId) {
  if (tabId) panel(tabId);
  const container = containerId ? $(containerId) : null;
  container?.scrollIntoView?.({ block: "center", behavior: "smooth" });
  const control = focusControlId ? $(focusControlId) : null;
  if (control) control.focus?.();
}
const THREE_SOURCES = [
  {
    id: "databento",
    label: "Databento",
    assetHint: "美股与 ETF（Equity）",
    stateKey: "databento",
    historyKey: "databento",
    credentialLabel: "Databento API Key",
    collectContainerId: "assetPanelEquity",
    collectControlId: "assetSourceEquity",
    collectBtnLabel: "前往 Equity 采集设置"
  },
  {
    id: "ibkr",
    label: "IBKR",
    assetHint: "指数与期货（Indi / Futures）",
    stateKey: "ib",
    historyKey: "ibkr",
    credentialLabel: "IBKR 只读参考行情通道",
    collectContainerId: "assetPanelIndi",
    collectControlId: "assetSourceIndi",
    collectBtnLabel: "前往 Indi / Futures 采集设置"
  },
  {
    id: "thetadata",
    label: "ThetaData",
    assetHint: "美股及指数期权（Option）",
    stateKey: "theta",
    historyKey: "thetadata",
    credentialLabel: "ThetaData API Key",
    collectContainerId: "assetPanelOption",
    collectControlId: "assetSourceOption",
    collectBtnLabel: "前往 Option 采集设置"
  }
];
function renderHistory(s, cfg) {
  const statusBox = $("historyStatus");
  const container = $("historySources");
  if (!statusBox || !container) return;
  statusBox.hidden = false;
  const history = cfg?.history || {};
  const sourceStates = cfg?.source_states || {};
  const waitReasons = {
    stale: "状态信号过期，已保留进度，条件恢复后自动继续",
    missing: "等待状态就绪，已保留进度，条件恢复后自动继续",
    overloaded: "主机繁忙或时钟待同步，已保留进度，条件恢复后自动继续",
    realtime: "实时采集优先，已保留进度，条件恢复后自动继续",
    rate_limited: "来源限流，冷却后自动继续（已保留进度）",
    busy: "等待前序回补完成，已保留进度，条件恢复后自动继续",
    unreported: "当日数据尚未发布，发布后自动继续",
    split_required: "正在细分时间区间，已保留进度，条件恢复后自动继续"
  };
  const errReasons = {
    unavailable: "来源暂不可用",
    not_entitled: "产品未获授权",
    payment_required: "报价非零，已停止下载",
    version: "当前发布版本未支持",
    scope_changed: "原名录超出范围，已阻断"
  };
  const procLabels = {
    running: ["运行中", "ok"],
    starting: ["启动中", "warn"],
    waiting: ["等待", "warn"],
    retrying: ["重试中", "warn"],
    recovering: ["恢复中", "warn"],
    attention: ["异常（需检查）", "bad"],
    offline: ["异常（离线）", "bad"],
    version: ["异常（版本未支持）", "bad"],
    scope_changed: ["异常（名录超出范围）", "bad"],
    unconfigured: ["未启动", "neutral"]
  };
  const summaryParts = [];
  const rows = THREE_SOURCES.map(src => {
    const saved = src.id === "databento" ? !!s.databento
      : src.id === "ibkr" ? !!s.ibkr
      : !!s.theta;
    const ibHasChannelCred = src.id === "ibkr" && !saved &&
      !!(s.channels?.paper?.configured || s.channels?.live?.configured);
    const enabled = src.id === "databento" ? !!cfg?.databento
      : src.id === "ibkr" ? !!cfg?.ib
      : !!(cfg?.theta && cfg.theta !== "off");
    const rawProc = sourceStates[src.stateKey];
    const hist = history[src.historyKey] || null;
    const histReason = hist?.reason || "";

    const credLabel = saved ? "凭据已保存" : ibHasChannelCred ? "未选行情通道" : "未配置";
    const credTone = saved ? "ok" : ibHasChannelCred ? "warn" : "neutral";
    const enabledLabel = enabled
      ? (src.id === "thetadata" && cfg?.theta ? "已启用（" + cfg.theta + "）" : "已启用")
      : "已关闭";
    const enabledTone = enabled ? "ok" : "neutral";

    let procLabel, procTone;
    if (!enabled) {
      procLabel = "未启动";
      procTone = "neutral";
    } else if (rawProc && procLabels[rawProc]) {
      [procLabel, procTone] = procLabels[rawProc];
    } else if (errReasons[histReason]) {
      procLabel = "异常";
      procTone = "bad";
    } else if (waitReasons[histReason]) {
      procLabel = "等待";
      procTone = "warn";
    } else {
      procLabel = "未启动";
      procTone = "neutral";
    }

    const completed = Number.isFinite(Number(hist?.completed)) ? Number(hist.completed) : 0;
    const hasPending = hist && hist.pending !== null && hist.pending !== undefined && Number.isFinite(Number(hist.pending));
    const pending = hasPending ? Number(hist.pending) : null;
    const total = hasPending ? completed + pending : null;
    const lastText = hist?.last_success ? formatTimestampWithZone(hist.last_success) : "";

    let progressMain = "";
    let progressMeta = "";
    let progressTone = "neutral";
    if (!saved) {
      progressMain = "未采集（未核验，不代表无缺口）";
      progressMeta = ibHasChannelCred
        ? "缺少：IBKR 参考行情通道选择"
        : "缺少：" + src.credentialLabel;
    } else if (!enabled) {
      progressMain = completed > 0
        ? "采集已关闭（历史已完成 " + completed + " 项，未核验，不代表无缺口）"
        : "采集已关闭，未执行回补（未核验，不代表无缺口）";
      if (lastText) progressMeta = "最近成功：" + lastText;
    } else {
      const countText = hasPending && total > 0
        ? "已完成 " + completed + " / 共 " + total + "（待处理 " + pending + "）"
        : completed > 0
          ? "已完成 " + completed + " 项"
          : "已完成 0（尚未核验，不代表无缺口）";
      if (errReasons[histReason] || procTone === "bad") {
        progressTone = "bad";
        progressMain = "异常：" + (errReasons[histReason] || procLabel) + " · " + countText;
      } else if (waitReasons[histReason]) {
        progressTone = "warn";
        progressMain = "等待原因：" + waitReasons[histReason] + " · " + countText;
      } else if (procTone === "warn") {
        progressTone = "warn";
        progressMain = "已保留进度，条件恢复后自动继续 · " + countText;
      } else {
        progressTone = completed > 0 ? "ok" : "info";
        progressMain = countText;
      }
      progressMeta = lastText ? ("最近成功：" + lastText) : "最近成功：暂无记录";
    }

    let guideText = "";
    let actionLabel = "";
    let actionHandler = null;
    if (!saved) {
      if (ibHasChannelCred) {
        guideText = "通道凭据已保存，请选择只读参考行情通道。";
        actionLabel = "选择参考行情通道";
        actionHandler = () => focusSectionTarget("channels", "marketChannelRow", "setMarketChannel");
      } else if (src.id === "ibkr") {
        guideText = "缺少 IBKR 通道凭据，请先接入 Paper 或 Live 通道。";
        actionLabel = "去「双通道与停单」配置";
        actionHandler = () => focusSectionTarget("channels", "channels", "channel");
      } else {
        guideText = "缺少 " + src.credentialLabel + "。";
        actionLabel = "去「连接与凭据」配置";
        actionHandler = () => focusSectionTarget(
          "connections",
          src.id === "databento" ? "eqConnection" : "thetaForm",
          null
        );
      }
    } else if (!enabled) {
      guideText = "凭据已保存，当前采集关闭；请开启对应资产采集。";
      actionLabel = src.collectBtnLabel;
      actionHandler = () => focusSectionTarget(null, src.collectContainerId, src.collectControlId);
    } else if (progressTone === "bad") {
      guideText = histReason === "not_entitled" || histReason === "payment_required"
        ? "请核对当前产品档位、许可与历史起点。"
        : "请核对数据源连接与采集设置。";
      actionLabel = src.collectBtnLabel;
      actionHandler = () => focusSectionTarget(null, src.collectContainerId, src.collectControlId);
    } else if (progressTone === "warn") {
      guideText = "已保留进度，条件恢复后自动继续";
    } else {
      guideText = "正常运行";
    }

    summaryParts.push(src.label + " · " + credLabel + " · " + enabledLabel + " · " + procLabel);

    const row = document.createElement("div");
    row.className = "sourceRow";
    row.setAttribute("role", "row");
    row.dataset.source = src.id;
    row.dataset.credentialState = saved ? "saved" : "unconfigured";
    row.dataset.collectionState = enabled ? "enabled" : "disabled";
    row.dataset.processState = rawProc || (enabled ? "unknown" : "unconfigured");

    const makeCell = (labelText, ...nodes) => {
      const cell = document.createElement("div");
      cell.className = "sourceCell";
      cell.setAttribute("role", "cell");
      const lbl = document.createElement("span");
      lbl.className = "cellLabel";
      lbl.textContent = labelText;
      cell.append(lbl, ...nodes);
      return cell;
    };

    const nameEl = document.createElement("span");
    nameEl.className = "sourceName";
    nameEl.textContent = src.label;
    const hintEl = document.createElement("span");
    hintEl.className = "sourceHint";
    hintEl.textContent = src.assetHint;

    const progEl = document.createElement("span");
    progEl.className = "sourceProgress";
    progEl.textContent = progressMain;
    const progNodes = [progEl];
    if (progressMeta) {
      const metaEl = document.createElement("span");
      metaEl.className = "sourceMeta";
      metaEl.textContent = progressMeta;
      progNodes.push(metaEl);
    }

    const guideWrap = document.createElement("div");
    guideWrap.className = "sourceGuide";
    const guideSpan = document.createElement("span");
    guideSpan.textContent = guideText;
    guideWrap.append(guideSpan);
    if (actionLabel && actionHandler) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "inlineLinkBtn";
      btn.dataset.action = saved && !enabled ? "open-collect" : !saved ? "open-credentials" : "inspect-collect";
      btn.dataset.source = src.id;
      btn.textContent = actionLabel;
      btn.onclick = actionHandler;
      guideWrap.append(btn);
    }

    row.append(
      makeCell("数据源", nameEl, hintEl),
      makeCell("凭证状态", makeStateSpan(credLabel, credTone)),
      makeCell("采集开关", makeStateSpan(enabledLabel, enabledTone)),
      makeCell("运行状态", makeStateSpan(procLabel, procTone)),
      makeCell("历史回补进度", ...progNodes),
      makeCell("下一步", guideWrap)
    );
    return row;
  });

  container.replaceChildren(...rows);
  text("sourceStates", summaryParts.join("；"));

  const extraBox = $("historyExtraSources");
  if (extraBox) {
    const coreKeys = new Set(["databento", "ibkr", "thetadata"]);
    const extras = Object.entries(history).filter(([k]) => !coreKeys.has(k));
    extraBox.hidden = !extras.length;
    extraBox.replaceChildren(...extras.map(([srcKey, item]) => {
      const li = document.createElement("li");
      const last = item?.last_success ? formatTimestampWithZone(item.last_success) : "暂无记录";
      const completed = item?.completed ?? 0;
      const pending = item?.pending;
      li.textContent = [
        srcKey.toUpperCase(),
        waitReasons[item?.reason] || errReasons[item?.reason] || (item?.reason === "ready" ? "正常运行" : "待核实"),
        pending != null ? ("已完成 " + completed + " / 共 " + (completed + pending)) : ("已完成 " + completed + " 项"),
        "最近成功：" + last
      ].join(" · ");
      return li;
    }));
  }
}
function renderStorageSync(s, cfg, form) {
  const budgetRaw = form?.elements?.namedItem("budget_gib")?.value || cfg?.budget_gib || 32;
  const budgetNum = Number(budgetRaw);
  const budgetText = Number.isFinite(budgetNum) && budgetNum > 0 ? String(budgetNum) : "32";
  if ($("storageCacheBudgetSummary")) {
    text(
      "storageCacheBudgetSummary",
      "当前可回收磁盘缓存预算：" + budgetText + " GiB（可按需调整，仅约束可回收本地磁盘缓存；采集中的账本与数据库需另留磁盘空间）。"
    );
  }
  const st = cfg?.storage_status;
  if ($("storageEncryptionStatus") && st) {
    const isLegacy = st.encryption === "legacy_encrypted" || st.encryption === "legacy_crypt" || !!st.legacy_encrypted;
    const encLabel = isLegacy
      ? "旧版加密主盘（可逐分区校验迁移至明文并保留回退）"
      : "明文存储（研究环境凭各自权限直接校验读取）";
    const stateLabel = { not_uploaded: "未上传", uploaded: "已上传", verified: "已校验", recoverable: "可恢复" }[st.state] || "待核实";
    const migLabels = { running: "迁移中", paused: "已暂停", completed: "已完成", failed: "迁移失败", rollback: "已回退", blocked: "已阻断", pending: "待迁移", verifying: "校验中", verified: "已校验" };
    const migText = st.migration?.state && st.migration.state !== "idle"
      ? " ｜ 迁移状态：" + (migLabels[st.migration.state] || "待核实")
      : "";
    text("storageEncryptionStatus", "存储格式：" + encLabel + " ｜ 状态：" + stateLabel + migText);
  }
  const tbody = $("storageSourceSyncBody");
  if (!tbody) return;
  const syncMap = {
    collection_disabled: ["未启用采集", "neutral"],
    archive_disabled: ["未开启归档", "neutral"],
    remote_unbound: ["未绑定主盘", "warn"],
    pending: ["待同步", "warn"],
    syncing: ["同步中", "info"],
    uploaded: ["已上传", "info"],
    verified: ["已校验", "ok"]
  };
  const backupMap = {
    collection_disabled: ["未启用采集", "neutral"],
    archive_disabled: ["未开启归档", "neutral"],
    remote_unbound: ["未绑定副本", "warn"],
    pending: ["待备份", "warn"],
    ready: ["已就绪", "info"],
    recoverable: ["可恢复", "ok"]
  };
  let items = Array.isArray(st?.sources) && st.sources.length ? st.sources : null;
  if (!items) {
    const driveOk = !!s?.drive;
    const remoteBound = !!cfg?.remote;
    const storeState = st?.state || (driveOk && remoteBound ? "uploaded" : "not_uploaded");
    const deriveRow = (source, label, enabled, archiveEnabled) => {
      if (!enabled) {
        return { source, label, sync_state: "collection_disabled", backup_state: "collection_disabled", detail: "未启用该来源采集，主盘同步与备份未运行（已有远端数据保留）" };
      }
      if (!archiveEnabled) {
        return { source, label, sync_state: "archive_disabled", backup_state: "archive_disabled", detail: "已启用采集，但未开启 Drive 明文归档至主盘与副本" };
      }
      if (!driveOk || !remoteBound) {
        return { source, label, sync_state: "remote_unbound", backup_state: "remote_unbound", detail: "已开启归档，但尚未连接 Drive 或未绑定历史主目录与副本目录" };
      }
      if (storeState === "recoverable") {
        return { source, label, sync_state: "verified", backup_state: "recoverable", detail: "已同步至 Drive 主盘与副本，可离线校验恢复" };
      }
      return { source, label, sync_state: "pending", backup_state: "pending", detail: "已绑定主盘与副本，等待后台归档任务同步并回读校验" };
    };
    items = [
      deriveRow("databento", "Databento", !!cfg?.databento, !!cfg?.databento),
      deriveRow("ibkr", "IBKR", !!cfg?.ib, !!(cfg?.ib && cfg?.archive_ib)),
      deriveRow("thetadata", "ThetaData", !!(cfg?.theta && cfg.theta !== "off"), !!(cfg?.theta && cfg.theta !== "off" && cfg?.archive_theta))
    ];
  }
  const byId = new Map(items.map(it => [it.source, it]));
  const ordered = ["databento", "ibkr", "thetadata"].map(id => byId.get(id)).filter(Boolean);
  tbody.replaceChildren(...ordered.map(row => {
    const tr = document.createElement("tr");
    tr.dataset.source = row.source;
    const tdName = document.createElement("td");
    tdName.textContent = row.label || row.source;
    const tdSync = document.createElement("td");
    const [sText, sTone] = syncMap[row.sync_state] || ["待核实", "neutral"];
    tdSync.append(makeStateSpan(sText, sTone));
    const tdBak = document.createElement("td");
    const [bText, bTone] = backupMap[row.backup_state] || ["待核实", "neutral"];
    tdBak.append(makeStateSpan(bText, bTone));
    const tdDetail = document.createElement("td");
    tdDetail.textContent = sanitizeDisplayReason(row.detail, "");
    tr.append(tdName, tdSync, tdBak, tdDetail);
    return tr;
  }));
}
function renderCatalogTracks(cfg) {
  const tracks = cfg.catalog_tracks;
  if (!tracks) return;
  const setTrack = (id, t) => {
    const el = $(id);
    if (!el || !t) return;
    const detail = sanitizeDisplayReason(t.detail || t.state, "—");
    const nextStep = t.next_step ? sanitizeDisplayReason(t.next_step, "") : "";
    el.textContent = [detail, nextStep].filter(Boolean).join(" · ");
  };
  setTrack("trackDriveSync", tracks.drive_sync);
  setTrack("trackCatalogEffective", tracks.catalog_effective);
  setTrack("trackMarketCollection", tracks.market_collection);
  setTrack("trackSubscriptionReceipt", tracks.subscription_receipt);
}
function renderDriveLayout(cfg) {
  const notice = $("driveLayoutNotice");
  const layout = cfg.drive_layout;
  const dirLabels = {
    config: "配置目录",
    "data/history": "历史行情",
    "data/macro": "宏观数据",
    "data/fundamentals": "财报与基本面",
    "data/universe": "股票名录",
    backups: "备份目录",
    research: "研究目录",
    strategies: "策略库"
  };
  const dirStatusLabels = {
    present: "已发现",
    missing: "未创建",
    denied: "无权限",
    error: "读取失败"
  };
  const categoryLabels = {
    macro: "宏观",
    fundamentals: "财报与基本面",
    calendar: "日历",
    news: "新闻",
    earnings: "财报"
  };
  const extStatusLabels = {
    ok: "正常",
    ready: "已就绪",
    pending: "待导入",
    paused: "已暂停",
    error: "异常",
    quarantined: "已隔离"
  };
  if (notice) {
    if (!layout) {
      notice.textContent = "连接 Google Drive 后将自动识别配置与数据目录。";
    } else {
      const modeLabels = {
        standard: "标准目录结构已识别",
        legacy_config: "兼容模式：仅识别到旧版配置目录（建议迁移至统一根目录）",
        legacy_data: "兼容模式：仅识别到旧版数据目录",
        ambiguous: "根目录结构不明确，请确认共同根目录",
        empty: "Google Drive 根目录为空",
        permission_denied: "Google Drive 目录权限不足，请检查授权范围",
        read_failed: "Google Drive 目录读取失败，请检查网络后重试"
      };
      const dirs = Object.entries(layout.directories || {})
        .map(([k, v]) => {
          const name = dirLabels[k] || "数据目录";
          const stText = v.status === "present" ? "已发现(" + v.entries + ")" : (dirStatusLabels[v.status] || "待核实");
          return name + "：" + stText;
        })
        .join(" · ");
      notice.textContent = (modeLabels[layout.layout_mode] || "目录状态待核实") + (dirs ? " ｜ " + dirs : "");
    }
  }
  const tbody = $("externalSourcesBody");
  if (tbody) {
    const sources = layout?.external_sources || [];
    if (!sources.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 5;
      td.textContent = layout ? "当前 Drive 目录未发现外部宏观、财报、日历或新闻来源。" : "尚未扫描 Drive 外部来源，请点击上方「重新识别目录」。";
      tr.append(td);
      tbody.replaceChildren(tr);
    } else {
      tbody.replaceChildren(...sources.map(src => {
        const tr = document.createElement("tr");
        const cells = [
          src.source,
          categoryLabels[src.category] || "外部数据",
          src.paused ? "已暂停" : (extStatusLabels[src.status] || "待核实"),
          (src.imported_count ?? 0) + "/" + (src.package_count ?? 0)
        ];
        for (const c of cells) {
          const td = document.createElement("td");
          td.textContent = String(c);
          tr.append(td);
        }
        const actTd = document.createElement("td");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = src.paused ? "恢复" : "暂停";
        btn.onclick = () => run(async () => {
          await request("external-source-toggle", { source: src.source, paused: !src.paused });
          return (src.paused ? "已恢复外部来源 " : "已暂停外部来源 ") + src.source;
        });
        actTd.append(btn);
        tr.append(actTd);
        return tr;
      }));
    }
  }
  if ($("externalAnomalies")) {
    const anomalies = layout?.anomalies || [];
    text("externalAnomalies", anomalies.length
      ? "隔离异常项（不影响正常行情采集）：" + anomalies.map(a => (a.source || a.bucket) + "：" + sanitizeDisplayReason(a.detail, "格式异常已隔离")).join("；")
      : "");
  }
}
function renderIntent(s,cfg) {
  const info=cfg.market_intent;
  const status=cfg.reference_status;
  const label={equities:"Equity（股票及 ETF）",futures:"期货",indexes:"指数",focus:"期权底层"};
  const format=ns=>ns?new Date(ns/1e6).toLocaleString("zh-CN"):"暂无";
  $("intentPanel").hidden=!info || !!cfg.manual || !!cfg.invalid;
  const oldItems=[...(cfg.indexes||[]),...(cfg.ib_futures||[]),...(cfg.vx?["VX 自动目录"]:[])];
  text("oldScope",oldItems.join(" · ")||"未设置");
  if ($("oldScopeDetails")) {
    $("oldScopeDetails").hidden = !(oldItems.length && (cfg.initial_indexes?.length || !info?.active));
  }
  renderCatalogTracks(cfg);
  renderDriveLayout(cfg);
  if(!info) return;
  const initial=cfg.initial_indexes||[];
  $("initialReferences").hidden=!initial.length;
  const group=$("initialIndexes");
  if(group.dataset.options!==initial.join(" ")){
    const form=$("collectForm");
    const prevChecked=new Map();
    for(const box of group.querySelectorAll('input[name="indexes"]')) {
      if(isFieldDirty(form,"indexes:"+box.value)) prevChecked.set(box.value,box.checked);
    }
    group.dataset.options=initial.join(" ");
    group.replaceChildren(...initial.map(name=>{
      const item=document.createElement("label"),input=document.createElement("input");
      input.type="checkbox"; input.name="indexes"; input.value=name;
      input.checked=prevChecked.has(name)?prevChecked.get(name):!!cfg.indexes?.includes(name);
      item.append(input," "+name);
      return item;
    }));
  }
  const active=info.mode==="active";
  text("workerVersion",cfg.worker_version ? formatUserError(cfg.worker_version, "当前版本暂不支持账户执行") : "");
  const proof=cfg.contract_status;
  text("contractStatus",proof && !proof.reason?
    ["合约快照本轮回读 "+format(proof.at),...Object.entries(proof.datasets).map(([key,row])=>
      (label[key] || key)+" · 已核验 "+row.committed+" · 受阻 "+row.blocked+(row.blocked?" · "+sanitizeDisplayReason(row.reason,"待核实"):""))].join("\n")
    :"");
  const intentNotice=info.root_notice && info.root_notice!==info.reason ? errors[info.root_notice] : "";
  text("intentStatus",[(info.reason==="ok"?"自动同步中":errors[info.reason]||"等待核验"),
    ...(intentNotice?[intentNotice]:[]),"上次应用 "+format(info.applied),"最近检查 "+format(info.checked)].join(" · "));

  // Always-visible active catalog view covering all 4 asset classes
  const eqCat = cfg.equity_catalog || {};
  const activeRoots = info.roots || {};
  const activeLines = [
    "Equity（股票及 ETF）：在采 " + (eqCat.active_count || 0) + " · 已退市 " + (eqCat.delisted_count || 0) + " · 待同步 " + (eqCat.pending_sync_count || 0) + (eqCat.active_symbols?.length ? " [" + eqCat.active_symbols.join(", ") + "]" : ""),
    "Futures（期货原文根）：" + ((activeRoots.futures || []).length ? activeRoots.futures.join(", ") : "无"),
    "Indi（指数原文根）：" + ((activeRoots.indexes || []).length ? activeRoots.indexes.join(", ") : "无"),
    "Option（底层原文根）：" + ((activeRoots.focus || []).length ? activeRoots.focus.join(", ") : "无") + (info.active_focus?.length ? " → 推导期权优先系列：" + info.active_focus.join(", ") : "")
  ];
  if (status?.target_names?.length) {
    activeLines.push("实际订阅定月合约/参考目标：" + status.target_names.join(", "));
  }
  if ($("activeCatalogView")) text("activeCatalogView", activeLines.join("\n"));

  // One-click full candidate preview view
  const previewPanel = $("previewCatalogPanel");
  const hasPreview = !!(info.preview && (info.preview_groups || info.diff));
  if (previewPanel) {
    previewPanel.hidden = !hasPreview;
    if (hasPreview) {
      const unchanged = !!info.unchanged;
      const expired = !!info.preview_expired;
      if ($("intentUnchangedNotice")) $("intentUnchangedNotice").hidden = !unchanged;
      if ($("intentExpiryNotice")) {
        $("intentExpiryNotice").hidden = !expired;
        if (expired) text("intentExpiryNotice", "当前候选预览已过期，请重新点击「从 Drive 读取并预览」后再应用。");
      }
      const pLines = [];
      if (info.is_first_apply) {
        const oldText = [...(cfg.indexes || []), ...(cfg.ib_futures || []), ...(cfg.vx ? ["VX 自动目录"] : [])].join(", ") || "无旧静态范围";
        pLines.push("首次应用接管范围：应用后将由统一 Drive 清单接管原有范围（" + oldText + "），不改写数据源选择或交易授权。");
      }
      const groups = info.preview_groups || {};
      if (!groups.equities) {
        pLines.push("Equity（股票及 ETF）：在采 " + (eqCat.active_count || 0) + " · 已退市 " + (eqCat.delisted_count || 0) + " · 待同步 " + (eqCat.pending_sync_count || 0) + (eqCat.active_symbols?.length ? " ｜ 代码：" + eqCat.active_symbols.join(", ") : ""));
      }
      for (const key of ["equities", "futures", "indexes", "focus"]) {
        const g = groups[key];
        if (!g) continue;
        const sourceName = typeof g.source_file === "string" && g.source_file
          ? g.source_file.split("/").pop()
          : (label[key] + "清单");
        pLines.push(
          label[key] + "（来源：" + sourceName + " · 共 " + g.candidate_count + " 项）：" + (g.candidate?.join(", ") || "无")
        );
        pLines.push(
          "  变更：新增 " + (g.added?.length ? g.added.join(", ") : "无") +
          " ｜ 移除 " + (g.removed?.length ? g.removed.join(", ") : "无") +
          " ｜ 未变化 " + (g.unchanged?.length || 0) + " 项"
        );
        if (g.quarantined?.length) {
          pLines.push("  隔离项：" + g.quarantined.map(q => q.symbol + "（" + sanitizeDisplayReason(q.reason, "待核验") + "）").join("；"));
        }
      }
      if (info.focus?.length) {
        pLines.push("推导出的期权优先系列：" + info.focus.join(", ") + "（区分于上方文件原文根代码）");
      }
      if (status?.target_names?.length) {
        pLines.push("当前实际订阅定月合约：" + status.target_names.join(", "));
      }
      if ($("previewCatalogView")) text("previewCatalogView", pLines.join("\n"));
    }
  }
  const rows=Object.keys(info.diff||info.roots||{}).flatMap(key=>{
    const diff=info.diff?.[key];
    return [
      label[key]+(info.mode==="disabled"?" · 停用前 ":" · 当前 ")+(info.roots[key]?.join(" ")||"无"),
      diff?.add.length?"新增 "+diff.add.join(" "):"",
      diff?.remove.length?"移除 "+diff.remove.join(" "):"",
      info.quarantine?.[key]?.length?"隔离 "+info.quarantine[key].join(" "):""
    ];
  }).filter(Boolean);
  if(info.focus) rows.push("候选优先系列 "+info.focus.join(" "));
  text("intentDiff",rows.join("\n"));
  $("intentPreview").disabled=!s.drive || info.mode==="unsupported";
  if ($("driveDiscoverBtn")) $("driveDiscoverBtn").disabled=!s.drive;
  $("intentActivate").disabled=!s.drive || !info.preview || !info.checked || !!info.preview_expired || (active && info.preview===info.active);
  if ($("intentCancelPreview")) $("intentCancelPreview").disabled=!info.preview;
  $("intentRollback").disabled=!info.can_rollback;
  $("intentDisable").disabled=!info.active || info.mode==="disabled";
  const verified=cfg.ib && cfg.references_only && info.active && info.mode!=="disabled" &&
    status && !status.stale && status.generation===info.active;
  text("intentCoverage",verified?
    "配置 "+status.configured+" 个根 · 已解析 "+status.resolved+" · 有许可 "+status.licensed+" · 实时 "+status.counts.realtime+" · 缺口 "+status.gaps:
    info.mode==="disabled"?errors.intent_disabled:
    info.active?(errors[cfg.ib_problem]||errors.intent_evidence):"尚未应用动态清单");
  if(!verified) {text("intentReceipts","暂无有效回执"); return;}
  const r=status.counts, h=status.history, a=status.allocation;
  const limits={unsupported_family:"未支持类别",ambiguous_identity:"身份冲突",awaiting_retry:"等待重试",
    unlicensed:"缺少许可",incomplete_spec:"规格缺失",wrong_month:"期限不合格",missing_liquidity:"缺少流动性证据",
    risk_monitor_unavailable:"无法监控",monitor_capacity:"监控占线受限",capacity:"额度不足"};
  const shortage=[], other=new Map();
  for(const [key,why] of Object.entries(status.constraints||{})){
    if(/^depth:\d+\/\d+$/.test(why)) shortage.push(key+" "+why.slice(6));
    else other.set(why,(other.get(why)||0)+1);
  }
  text("intentReceipts",["截至 "+format(status.asof),
    "计划期货 "+a.futures+" · 指数 "+a.indexes+" · 宽度 "+a.breadth+" · 剩余 "+a.free,
    "申请 "+r.requested+" · 确认 "+r.confirmed+" · 实时 "+r.realtime,
    "实收期货 "+r.realtime_futures+" · "+(status.target_futures_met?"达到 80 条目标":"低于 80 条目标")+" · 实收指数 "+r.realtime_indexes,
    ...shortage.map(v=>"档位不足 "+v),
    ...Array.from(other,([why,count])=>(limits[why]||"待核对")+" "+count),
    "延迟 "+r.delayed+" · 拒绝 "+r.denied+" · 无回执 "+r.silent+" · 释放中 "+r.releasing,
    "历史请求余量 "+status.history_slots+" · 历史窗口 "+h.window+" · 排队 "+h.queued+" · 受阻 "+h.blocked+" · 冲突 "+h.conflicts,
    status.monitoring_evidence?"风险监控 "+status.monitors+" · 无法监控 "+status.unavailable_monitors:"未核验持仓和委托范围",
    "衍生品委托关闭",...Object.entries(status.review).map(([k,v])=>k+" · "+(v==="waiting_details"?"等待合约详情":"合约证据待核对")),
    status.target_names.join(" ")].join("\n"));
}
for(const operation of ["preview","activate","rollback","disable"]){
  $("intent"+operation[0].toUpperCase()+operation.slice(1)).onclick=()=>run(async()=>{
    const info=state.production.market_intent;
    const generation=operation==="preview"?"":operation==="activate"?info.preview:info.active;
    await request("market-intent",{operation,generation});
    if(operation==="preview") {
      const next=state.production.market_intent;
      if(next?.unchanged) return "已从 Drive 读取：与当前清单一致，无需操作。";
      if(next?.preview) return "已从 Drive 读取候选预览，请核对后决定是否应用。";
    }
    return "操作已记录，请查看同步状态与回执。";
  });
}
if ($("intentCancelPreview")) {
  $("intentCancelPreview").onclick=()=>run(async()=>{
    await request("market-intent",{operation:"cancel_preview",generation:""});
    return "已取消本次预览，当前生效清单未变化。";
  });
}
if ($("driveDiscoverBtn")) {
  $("driveDiscoverBtn").onclick=()=>run(async()=>{
    await request("drive-discover",{});
    return "已重新识别 Drive 目录结构与外部来源。";
  });
}
if ($("catalogRestoreBtn")) {
  $("catalogRestoreBtn").onclick=()=>run(async()=>{
    const res=await request("catalog-restore",{});
    const st=res?.restore?.status;
    if(st==="restored") return "已从 Drive 恢复统一股票/ETF 清单（共 "+res.restore.restored+" 条，含已退市记录）。";
    if(st==="already_populated") return "本机名录已有记录，未覆盖。";
    if(st==="remote_empty") return "Drive 远端名录目录为空。";
    return "恢复未完成，请核对 Google Drive 权限或网络后重试。";
  });
}
if ($("catalogSyncBtn")) {
  $("catalogSyncBtn").onclick=()=>run(async()=>{
    const res=await request("catalog-sync",{});
    const st=res?.sync?.status;
    if(st==="synced") return "名录已增量写回 Drive 并回读校验通过。";
    if(st==="retry_pending") return "Drive 暂不可写，变更保持待同步状态，恢复后可重试。";
    return "名录同步状态已更新。";
  });
}
function renderIbCollectSummary(s, cfg) {
  const active = s.marketChannel;
  const activeLabel = channelNames[active];
  const sourceText = activeLabel
    ? "行情通道 · " + activeLabel + "（只读）"
    : s.ibkr
      ? "旧版独立行情配置" + (s.mode ? "（" + (channelNames[s.mode] || "待核实") + "）" : "") + "，切换后将停用旧行情网关"
      : "行情通道 · 未选择（请先在「双通道与停单」配置 Paper 或 Live）";
  text("ibCollectSource", sourceText);
  const gw = active ? s.channelGateways?.[active] : (s.ibkr ? s.gateway : null);
  const gwText = active && s.channels?.[active]?.simulated
    ? "只读连接：回放演练（未连券商）"
    : ({
      ready: "只读连接：已就绪",
      external: "只读连接：外部管理",
      startup: "只读连接：登录中",
      waiting_for_2fa: "只读连接：等待手机验证",
      needs_attention: "只读连接：需检查",
      backoff: "只读连接：等待重试",
      stopped: "只读连接：未连接（网关已停止）"
    })[gw] || "只读连接：未配置";
  const enabledText = cfg.ib ? "采集开关：已启用" : "采集开关：未启用";
  const ref = cfg.reference_status;
  let receptionText;
  if (!cfg.ib) {
    receptionText = "实际收数：未启用采集";
  } else if (ref && !ref.stale && ref.counts?.realtime > 0) {
    receptionText = "实际收数：实时已收数（实时 " + ref.counts.realtime + " 条，期货 " + ref.counts.realtime_futures + "，指数 " + ref.counts.realtime_indexes + "）";
  } else if (ref && !ref.stale) {
    receptionText = "实际收数：暂无实时回执（已申请 " + (ref.counts?.requested ?? 0) + "，确认 " + (ref.counts?.confirmed ?? 0) + "，缺口 " + (ref.gaps ?? 0) + "）";
  } else if (cfg.history?.ibkr?.completed > 0) {
    receptionText = "实际收数：暂无实时回执，历史已完成 " + cfg.history.ibkr.completed + " 项";
  } else if (cfg.ib_report && Object.values(cfg.ib_report.days || {}).some(days => Object.values(days).some(k => k === "complete" || k === "settled_sparse"))) {
    receptionText = "实际收数：仅有历史分钟证据，实时收数未确认";
  } else {
    receptionText = "实际收数：尚未收到有效回执（连接就绪与启用开关不代表已实际收数）";
  }
  text("ibCollectStates", [gwText, enabledText, receptionText].join(" ｜ "));
}
function renderEquityPlanPreview(form, cfg) {
  const box = $("equityPlanPreview");
  if (!box || !form) return;
  const src = form.elements.namedItem("asset_source_equity")?.value || "";
  if (src !== "databento") {
    box.textContent = "未选择 Equity 数据源，不触发 Databento 请求。";
    return;
  }
  const miniMode = form.elements.namedItem("eq_mini_mode")?.value || "off";
  const miniStart = form.elements.namedItem("eq_mini_start")?.value || "";
  const miniEndMode = form.elements.namedItem("eq_mini_end_mode")?.value || "continuous";
  const miniEnd = miniEndMode === "fixed" ? (form.elements.namedItem("eq_mini_end")?.value || "") : "持续更新至最新可用日";
  const dailyOn = !!form.elements.namedItem("eq_daily")?.checked;
  const dailyStart = form.elements.namedItem("eq_daily_start")?.value || "";
  const dailyEndMode = form.elements.namedItem("eq_daily_end_mode")?.value || "continuous";
  const dailyEnd = dailyEndMode === "fixed" ? (form.elements.namedItem("eq_daily_end")?.value || "") : "持续更新至最新可用日";
  const trades = form.elements.namedItem("eq_tick_trades_mode")?.value || "off";
  const mbp1 = form.elements.namedItem("eq_tick_mbp1_mode")?.value || "off";
  const tickLabels = { off: "关闭", live: "仅实时", history: "仅历史", live_and_history: "实时及历史" };
  const plan = cfg?.equity_plan || {};
  const lines = [];
  if (miniMode === "live_only") {
    lines.push("MINI 分钟线：仅实时流（绝不请求历史分钟）");
  } else if (miniMode === "off") {
    lines.push("MINI 分钟线：已关闭");
  } else {
    lines.push("MINI 分钟线（" + (miniMode === "history_only" ? "仅历史" : "实时+历史") + "）：起点 " + (miniStart || "未填") + " → " + miniEnd + (plan.mini?.ingested_latest_day ? "（已入库最新日 " + plan.mini.ingested_latest_day + "）" : ""));
  }
  if (dailyOn) {
    lines.push("SUMMARY 日线：起点 " + (dailyStart || "未填") + " → " + dailyEnd + (plan.daily?.ingested_latest_day ? "（已入库最新日 " + plan.daily.ingested_latest_day + "）" : ""));
  } else {
    lines.push("SUMMARY 日线：已关闭");
  }
  const tickWarnings = [];
  if (trades === "history" || trades === "live_and_history" || mbp1 === "history" || mbp1 === "live_and_history") {
    tickWarnings.push("⚠ 当前适配器暂不支持历史逐笔/盘口回补");
  }
  if (mbp1 === "live" && !["live_only", "live_and_history"].includes(miniMode)) {
    tickWarnings.push("⚠ 实时 MBP-1 依赖 MINI 实时流");
  }
  lines.push(
    "Tick：Trades " + (tickLabels[trades] || "关闭") + (trades === "live" ? "（实时可用）" : "") +
    " ｜ MBP-1 " + (tickLabels[mbp1] || "关闭") + (mbp1 === "live" ? "（实时可用）" : "") +
    "；历史 Trades/MBP-1 当前适配器暂不支持历史逐笔/盘口回补" +
    (tickWarnings.length ? "（" + tickWarnings.join("；") + "）" : "")
  );
  const legacyNotices = plan.ticks?.legacy_history_tick_notices || cfg?.legacy_history_tick_notices || [];
  for (const notice of legacyNotices) {
    if (notice?.reason) lines.push("旧配置降级提示：" + notice.reason);
  }
  if (plan.mini?.cost_check?.backfill_blocked || plan.daily?.cost_check?.backfill_blocked) {
    lines.push("费用核验提醒：存在非零或无法核实的回补估价，已仅阻止对应历史回补，不影响实时流。");
  }
  box.textContent = lines.join("\n");
}
function renderAssetPanels(s, cfg, form) {
  const sources = deriveAssetSources(cfg);
  const srcName = { "": "未选来源", thetadata: "ThetaData", ibkr: "IBKR", databento: "Databento" };
  const setBadge = (id, src) => {
    const el = $(id);
    if (!el) return;
    el.textContent = srcName[src] || "已选择";
    el.classList.toggle("ok", !!src);
  };
  const optSrc = form.elements.namedItem("asset_source_option")?.value ?? sources.option;
  const indiSrc = form.elements.namedItem("asset_source_indi")?.value ?? sources.indi;
  const eqSrc = form.elements.namedItem("asset_source_equity")?.value ?? sources.equity;
  const futSrc = form.elements.namedItem("asset_source_futures")?.value ?? sources.futures;
  setBadge("assetOptionSourceBadge", optSrc);
  setBadge("assetIndiSourceBadge", indiSrc);
  setBadge("assetEquitySourceBadge", eqSrc);
  setBadge("assetFuturesSourceBadge", futSrc);

  // Level 2 -> Level 3 progressive disclosure
  if ($("providerOptionTheta")) $("providerOptionTheta").hidden = optSrc !== "thetadata";
  if ($("providerIndiIbkr")) $("providerIndiIbkr").hidden = indiSrc !== "ibkr";
  if ($("providerEquityDatabento")) $("providerEquityDatabento").hidden = eqSrc !== "databento";
  if ($("providerFuturesIbkr")) $("providerFuturesIbkr").hidden = futSrc !== "ibkr";

  // Fixed end-date inputs
  const miniEndMode = form.elements.namedItem("eq_mini_end_mode")?.value || "continuous";
  if ($("eqMiniEndRow")) $("eqMiniEndRow").hidden = miniEndMode !== "fixed";
  const dailyEndMode = form.elements.namedItem("eq_daily_end_mode")?.value || "continuous";
  if ($("eqDailyEndRow")) $("eqDailyEndRow").hidden = dailyEndMode !== "fixed";

  // ThetaData tier eligibility locks (never force live_trades on, and never wipe when Option panel is hidden!)
  if (optSrc === "thetadata") {
    const tierVal = form.elements.namedItem("theta")?.value || "off";
    const rank = THETA_TIER_RANK[tierVal] || 0;
    for (const [itemKey, meta] of Object.entries(THETA_ITEM_META)) {
      const box = form.elements.namedItem("theta_item_" + itemKey);
      if (!box) continue;
      const entitled = rank >= THETA_TIER_RANK[meta.tier];
      box.disabled = !entitled;
      if (!entitled) box.checked = false;
    }
  }

  // Catalog summaries per class
  const roots = cfg.market_intent?.roots || {};
  const focus = cfg.market_intent?.active_focus || cfg.market_intent?.focus || [];
  if ($("assetOptionCatalogSummary")) {
    text("assetOptionCatalogSummary", "统一清单底层根：" + ((roots.focus || []).join(", ") || "暂无") + (focus.length ? " ｜ 推导优先系列：" + focus.join(", ") : ""));
  }
  if ($("thetaFocusCoverage")) {
    text("thetaFocusCoverage", "优先底层清单（" + (roots.focus?.length || 0) + " 项）与实际 ThetaData 返回覆盖分开核算，缺失数据绝不记为完整覆盖。");
  }
  if ($("assetIndiCatalogSummary")) {
    const idxList = roots.indexes?.length ? roots.indexes : (cfg.indexes || []);
    text("assetIndiCatalogSummary", "统一清单指数：" + (idxList.length ? idxList.join(", ") : "暂无"));
  }
  if ($("assetFuturesCatalogSummary")) {
    const futList = roots.futures?.length ? roots.futures : (cfg.ib_futures || []);
    text("assetFuturesCatalogSummary", "统一清单期货根：" + (futList.length ? futList.join(", ") : "暂无"));
  }
  // Per-index status list (Indi only; no futures rollover/volume)
  if ($("ibIndiStatusList")) {
    const report = cfg.ib_report?.days || {};
    const idxList = roots.indexes?.length ? roots.indexes : (cfg.indexes || []);
    if (!idxList.length) {
      text("ibIndiStatusList", "尚未配置指数代码。");
    } else {
      const idxMap = { not_entitled: "缺权限", no_trade: "未开市/无成交", gap: "未收到/缺口", complete: "已入库", settled_sparse: "已入库（稀疏复核）", pending: "待核验" };
      text("ibIndiStatusList", idxList.map(sym => {
        const days = report[sym];
        const latest = days ? Object.entries(days).slice(-1)[0] : null;
        return sym + " · " + (latest ? latest[0] + " " + (idxMap[latest[1]] || "待核验") : "未收到/待核验");
      }).join("\n"));
    }
  }
  // Futures dated contracts expandable view
  if ($("ibFuturesContracts")) {
    const ref = cfg.reference_status;
    const futTargets = (ref?.targets || []).filter(t => (t.asset || t.kind) === "future");
    const futStateMap = { realtime: "实时已收数", confirmed: "已确认", pending: "待核验", delayed: "延迟", denied: "无权限", silent: "暂无回执" };
    if (futTargets.length) {
      text("ibFuturesContracts", futTargets.map(t =>
        [t.name || t.symbol, t.last_trade_date ? "最后交易日 " + t.last_trade_date : "", t.next_roll_date ? "下一换月 " + t.next_roll_date : "", futStateMap[t.state] || sanitizeDisplayReason(t.state, "待核验")].filter(Boolean).join(" · ")
      ).join("\n") + "\n说明：换月只切行情，绝不自动移动持仓。");
    } else {
      text("ibFuturesContracts", "暂无已解析的期货定月合约回执（应用统一清单并连接 IBKR 只读通道后显示实际合约、最后交易日与下一换月；换月只切行情，不移动持仓）。");
    }
  }
  // Equity read-only catalog summary
  const eqCat = cfg.equity_catalog || {};
  if ($("equityCatalogSummary")) {
    text("equityCatalogSummary", "在采 " + (eqCat.active_count || 0) + " · 已退市 " + (eqCat.delisted_count || 0) + " · 待同步 " + (eqCat.pending_sync_count || 0) + " · 最近同步 " + (eqCat.last_sync_at || "暂无"));
  }
  if ($("equityCatalogDetail")) {
    const syms = eqCat.symbols || [];
    const symStatusMap = { active: "在采", delisted: "已退市", pending: "待核验" };
    const symSyncMap = { synced: "已同步", pending: "待同步", retry_pending: "待重试", failed: "同步失败" };
    text("equityCatalogDetail", syms.length
      ? syms.map(r => r.symbol + " (" + r.venue + ") · " + (symStatusMap[r.status] || "待核验") + " · 生效 " + r.effective_date + (r.delist_date ? " · 退市 " + r.delist_date : "") + " · " + (symSyncMap[r.sync_state] || "待核实")).join("\n")
      : "当前本机统一名录为空。");
  }
  if ($("catalogRestoreBtn")) $("catalogRestoreBtn").disabled = !s.drive;
  if ($("catalogSyncBtn")) $("catalogSyncBtn").disabled = !s.drive;

  // IBKR single shared 100-line budget detail
  const budget = cfg.ibkr_shared_budget;
  if ($("ibSharedBudgetDetail") && budget) {
    text("ibSharedBudgetDetail",
      "共享预算：总行情线 " + budget.total_lines +
      " − 生效预留 " + budget.effective_reserve + "（用户预留 " + budget.user_reserve + "，系统最低 " + budget.system_min_reserve + "）" +
      "= 最多常驻 " + budget.shared_limit + " 条 ｜ 当前汇总占用 " + budget.total_used +
      "（Indi " + budget.indi_used + " + Futures " + budget.futures_used + " + 换月重叠 " + budget.roll_overlap + "）" +
      " · 剩余 " + budget.remaining + (budget.over_budget ? " · ⚠ 超出共享上限" : "")
    );
  }
  const migration = $("historyMigrationPanel");
  if (migration) migration.hidden = !(cfg.storage_status?.migration_required || cfg.storage_status?.legacy_encrypted || ["legacy_encrypted", "legacy_crypt"].includes(cfg.storage_status?.encryption));
  renderStorageSync(s, cfg, form);
  renderEquityPlanPreview(form, cfg);
}
function updateSourceSwitchPreview(form, cfg) {
  const box = $("sourceSwitchPreview");
  if (!box || !form || !cfg) return;
  const saved = deriveAssetSources(cfg);
  const current = {
    option: form.elements.namedItem("asset_source_option")?.value ?? saved.option,
    indi: form.elements.namedItem("asset_source_indi")?.value ?? saved.indi,
    equity: form.elements.namedItem("asset_source_equity")?.value ?? saved.equity,
    futures: form.elements.namedItem("asset_source_futures")?.value ?? saved.futures
  };
  const labels = { option: "Option（期权）", indi: "Indi（指数）", equity: "Equity（股票及 ETF）", futures: "Futures（期货）" };
  const providerNames = { "": "未选择", thetadata: "ThetaData", ibkr: "IBKR", databento: "Databento" };
  const notes = [];
  for (const cls of ["option", "indi", "equity", "futures"]) {
    if (current[cls] !== saved[cls]) {
      const from = providerNames[saved[cls]] || "未选择";
      const to = current[cls] ? (providerNames[current[cls]] || "已选择") : "不采集";
      const hasSaved = !!(current[cls] && cfg.source_profiles?.[cls]?.[current[cls]]);
      notes.push(labels[cls] + "：将从「" + from + "」切换为「" + to + "」（保留统一标的清单与交易授权" + (hasSaved ? "，将自动恢复此前保存的该来源参数" : "") + "）。");
    }
  }
  box.textContent = notes.join(" ");
  box.hidden = !notes.length;
}
// A first-use suggestion belongs to the unsaved form, never to the grant.
// Status polls reinstall the change handler, so keep edits until a clean render.
function suggestMini(form, target) {
  const draft = firstMiniDraft;
  if (!draft || !target?.name) return;
  const mode = form.elements.namedItem("eq_mini_mode");
  const start = form.elements.namedItem("eq_mini_start");
  if (!mode || !start) return;
  if (target.name === "asset_source_equity" || target.name === "databento") {
    if (draft.edited) return;
    const on = form.elements.namedItem("asset_source_equity")?.value === "databento";
    mode.value = on ? "live_and_history" : "off";
    start.value = on ? draft.start : "";
  } else if (target.name.startsWith("eq_")) {
    draft.edited = true;
    if (target === start) draft.manualDate = true;
    if (target === mode && !draft.manualDate) {
      start.value = ["history_only", "live_and_history"].includes(mode.value) ? draft.start : "";
    }
  }
}
function renderCollection(s) {
  const cfg=s.production;
  $("collectionTab").hidden=!cfg;
  $("eqConnection").hidden=!cfg;
  if(!cfg) return;
  renderIbCollectSummary(s,cfg);
  renderHistory(s,cfg);
  renderIntent(s,cfg);
  const directory=cfg.listing_status;
  text("directoryStatus",directory?directory.day+" · 待核验 "+directory.unresolved+" · 冲突 "+directory.conflicts+
    " · 缺行观察 "+directory.missing+" · 公开证据待复核 "+directory.pending+
    (directory.cloud==="verified"?" · 名录已回读":" · 云端未获授权或未回读"):
    "统一股票/ETF 名录由 Google Drive 自动同步维护。");
  syncMarketQueryDefaults(cfg);
  setStateBadge($("eqKey"), s.databento ? "凭据已保存" : "未配置", s.databento ? "ok" : "neutral");
  const observed=cfg.databento_status, history=observed?.coverage;
  const reasons={pending:"待核对",missing:"零回执",incomplete:"回执不全",partial:"映射不全",not_found:"无映射",
    unavailable:"来源暂不可用",not_entitled:"未授权",payment_required:"报价非零",rate_limited:"限流",
    split_required:"需拆批",unreported:"尚未报告"};
  const outstanding=Object.entries(history?.backlog_by_cause||{}).map(([cause,n])=>{
    const [product,...reason]=cause.split("_");
    return (product==="mini"?"MINI 分钟":"SUMMARY 日线")+" · "+(reasons[reason.join("_")]||"待核对")+" "+n;
  });
  const progress=history&&(history.completed||history.pending||history.blocked)
    ?"已完成 "+history.completed+"，待处理 "+history.pending+"，缺口 "+history.gaps+
      "，受限 "+history.blocked+"，已归档 "+history.archived
    :"暂无历史回执，覆盖待核实";
  if(history?.next_retry_at) outstanding.push("最早可重试 "+formatTimestampWithZone(history.next_retry_at));
  text("databentoStatus",cfg.databento?["Databento · 名录 "+(observed?.symbols??"待核实"),progress,...outstanding].join(" ｜ "):"");
  const form=$("collectForm");
  const collectSubmitBtn=form.querySelector('button:not([type=button])');
  if(collectSubmitBtn) collectSubmitBtn.disabled=!!(s.orders || s.signals || cfg.invalid || cfg.manual);
  const expanded=new Set(Array.from($("marketTasks").querySelectorAll("details[open]"),e=>e.dataset.request));
  $("marketTasks").replaceChildren();
  if(cfg.manual || cfg.invalid) {
    text("marketRequestsStatus","");
    text("macroImportStatus","");
  }
  if(cfg.manual) {
    text("collectHelp",errors.manual_collection);
    return;
  }
  if(cfg.invalid) {
    text("collectHelp","本机配置无法通过校验。请核对权限或从加密快照恢复。");
    return;
  }
  const tick=cfg.market_requests_status;
  const grants=cfg.market_request_sources||{};
  const miniMode=deriveMiniMode(cfg);
  text("marketCapabilities",[
    ["databento","Databento", [miniMode!=="off"&&miniMode!=="live_only"&&"MINI 1m",cfg.eq_daily&&"SUMMARY 1d"].filter(Boolean).join("、")],
    ["ibkr","IBKR","指数和期货分钟线"],["thetadata","ThetaData","期权链、持仓量及订阅内的价格、Greeks、成交报价"]
  ].map(([key,label,scope])=>label+" · "+(grants[key]&&scope?scope:"未启用或未授权")).join(" ｜ "));
  const stages={ready:"已验证",pending:"等待",blocked:"受阻"};
  for(const task of tick?.tasks||[]){
    const box=document.createElement("details"), heading=document.createElement("summary");
    const progressText=r=>[r.verified+"/"+r.required,stages[r.state]||"待核实",r.code?sanitizeDisplayReason(r.code,""):""].filter(Boolean).join(" · ");
    heading.textContent=task.request.slice(0,12)+" · "+progressText(task);
    box.dataset.request=task.request;
    box.open=expanded.has(task.request);
    box.append(heading);
    for(const row of task.datasets){
      const line=document.createElement("p");
      line.textContent=[row.instrument_id,row.source,row.product,row.frequency,progressText(row)].filter(Boolean).join(" · ");
      box.append(line);
    }
    if(task.state==="pending"){
      const button=document.createElement("button");
      button.type="button";
      button.disabled=task.cancelling;
      button.textContent=task.cancelling?"正在取消":"取消此请求";
      button.onclick=()=>run(async()=>{
        if(!confirm("取消请求 "+task.request.slice(0,12)+"？已采集数据和其他请求将保留。"))return;
        await request("production",{cancel_market_request:task.request});
        return "已登记取消，将在下一轮检查时撤销提级。";
      });
      box.append(button);
    }
    $("marketTasks").append(box);
  }
  const messages={waiting:"等待主生产机检查",version:"当前版本缺少补采组件",unavailable:"请核对通道配置和采集授权"};
  const feedback=tick?.imported?" · 导入反馈 "+tick.imported:"";
  text("marketRequestsStatus",!tick?"":tick.state==="checked"?
    "本次检查 · 就绪 "+tick.ready+" · 等待 "+tick.pending+" · 受阻 "+tick.blocked+
    " · 待检查 "+tick.remaining+" · 导入反馈 "+tick.imported+
    " · 异常 "+(tick.invalid+tick.unavailable+tick.projection_failed+tick.invalid_feedback):
    (messages[tick.state]||"状态待核实")+feedback);
  const macroStatus=cfg.macro_import_status;
  const macroStates={imported:"已导入新包",no_new_packages:"目录存在，无新包",directory_missing:"目录不存在",
    permission_denied:"无权访问目录",transport_error:"云盘连接失败",setup_root_config_only:errors.setup_root_config_only,
    setup_root_data_only:errors.setup_root_data_only,setup_root_ambiguous:errors.setup_root_ambiguous,
    source_conflict:"来源标识冲突",unknown_source:"未知来源已跳过",invalid_path:"非法目录名已跳过",
    unexpected_file:"非来源子目录已跳过",invalid_package_name:"文件名非 SHA-256 ZIP",
    invalid_package_type:"包类型或清单校验失败",checksum_mismatch:"SHA-256 摘要不匹配",attention:"部分来源需核对"};
  if(!cfg.macro_source || !macroStatus) text("macroImportStatus","");
  else {
    const parts=[macroStates[macroStatus.state]||"状态待核对"];
    if(macroStatus.root_notice && macroStatus.root_notice!==macroStatus.state && errors[macroStatus.root_notice])
      parts.push(errors[macroStatus.root_notice]);
    const srcItems=Object.entries(macroStatus.sources||{}).map(([src,row])=>
      src+"："+(macroStates[row.status]||sanitizeDisplayReason(row.status,"状态待核对"))+(row.last_imported_at?"（上次导入 "+row.last_imported_at+"）":""));
    if(srcItems.length) parts.push(srcItems.join("；"));
    if(macroStatus.anomalies?.length)
      parts.push("跳过异常项 "+macroStatus.anomalies.map(a=>(a.source||a.entry||a.category)+"（"+(macroStates[a.reason]||sanitizeDisplayReason(a.reason,"异常待核对"))+"）").join("、"));
    text("macroImportStatus",parts.join(" · "));
  }
  const report=cfg.ib_report;
  const labels={not_entitled:"未授权",no_trade:"确认无成交",settled_sparse:"已复核部分分钟无成交",gap:"数据缺口",complete:"已齐备",pending:"待处理"};
  const sharedLimit=cfg.ibkr_shared_budget?.shared_limit ?? Math.max(0, (cfg.ib_lines||100) - Math.max(cfg.ib_reserve||0, 5));
  text("ibUsage",errors[cfg.ib_problem] || (cfg.ib ? "实时清单 "+cfg.ib_usage+" / "+sharedLimit+" 条（共享上限）" : "未启用"));
  text("ibReport",report ? [report.start+" 至 "+report.end+" · 仅历史分钟账本",
    ...Object.entries(report.days).map(([symbol,days])=>symbol+" · "+(
      Object.entries(days).map(([day,kind])=>day.slice(5)+" "+labels[kind]).join("，") || "暂无证据"))].join("\n") : "");
  const sources=deriveAssetSources(cfg);
  const applyCollectControl=(input)=>{
    if(input.type==="file") return;
    if(input.name==="indexes") input.checked=!!cfg.indexes?.includes(input.value);
    else if(input.name==="ib_futures") input.value=(cfg.ib_futures||[]).join(" ");
    else if(input.name==="location") input.value=cfg.external?"keep":"";
    else if(input.name==="asset_source_option") input.value=sources.option;
    else if(input.name==="asset_source_indi") input.value=sources.indi;
    else if(input.name==="asset_source_equity") input.value=sources.equity;
    else if(input.name==="asset_source_futures") input.value=sources.futures;
    else if(input.name==="eq_mini_mode") input.value=miniMode;
    else if(input.name==="eq_mini_start") input.value=String(cfg.eq_mini_start || (miniMode!=="live_only" ? cfg.eq_start : "") || "");
    else if(input.name==="eq_daily_start") input.value=String(cfg.eq_daily_start || (cfg.eq_daily ? cfg.eq_start : "") || "");
    else if(input.name==="eq_tick_mbp1_mode") input.value=String(cfg.eq_tick_mbp1_mode || (cfg.eq_l1 ? "live" : "off"));
    else if(input.name==="eq_tick_trades_mode") input.value=String(cfg.eq_tick_trades_mode || "off");
    else if(input.name==="ib_indi_start") input.value=String(cfg.ib_indi_history_start || "");
    else if(input.name==="ib_indi_end") input.value=String(cfg.ib_indi_history_end || "");
    else if(input.name==="ib_futures_start") input.value=String(cfg.ib_futures_history_start || "");
    else if(input.name==="ib_futures_end") input.value=String(cfg.ib_futures_history_end || "");
    else if(input.name.startsWith("theta_item_")) {
      input.checked=deriveThetaItemChecked(cfg, input.name.slice("theta_item_".length));
    } else if(Object.hasOwn(cfg,input.name)) {
      if(input.type==="checkbox") input.checked=!!cfg[input.name];
      else input.value=String(cfg[input.name] ?? "");
    }
  };
  const syncCollectUi=()=>{
    const loc=form.elements.namedItem("location");
    const keepOpt=loc?.querySelector("[value=keep]");
    if(keepOpt) keepOpt.hidden=!cfg.external;
    const mount=loc?.value==="mount";
    $("mountRow").hidden=!mount;
    const cacheEl=form.elements.namedItem("cache");
    if(cacheEl) cacheEl.required=mount;
    const needs=form.elements.namedItem("market_requests_enabled");
    const designate=form.elements.namedItem("market_requests_new_history");
    if(needs && designate) {
      designate.disabled=!needs.checked;
      if(!needs.checked) designate.checked=false;
    }
    renderAssetPanels(s, cfg, form);
    updateSourceSwitchPreview(form, cfg);
  };
  form.onchange=(ev)=>{
    const t=ev.target;
    if(t?.name==="asset_source_option") {
      const th=form.elements.namedItem("theta");
      if(th) {
        if(t.value==="") {
          if(th.value && th.value!=="off") th.dataset.prevTier=th.value;
          th.value="off";
        } else if(th.value==="off") {
          const savedTheta=th.dataset.prevTier || cfg.source_profiles?.option?.thetadata?.theta || (cfg.theta && cfg.theta!=="off" ? cfg.theta : "");
          if(savedTheta && savedTheta!=="off") th.value=savedTheta;
        }
      }
    } else if(t?.name==="theta") {
      const optSel=form.elements.namedItem("asset_source_option");
      if(optSel) optSel.value=t.value==="off" ? "" : "thetadata";
    } else if(t?.name==="asset_source_equity") {
      const db=form.elements.namedItem("databento");
      if(db) db.checked=t.value==="databento";
    } else if(t?.name==="databento") {
      const eqSel=form.elements.namedItem("asset_source_equity");
      if(eqSel) eqSel.value=t.checked ? "databento" : "";
    } else if(t?.name==="asset_source_indi" || t?.name==="asset_source_futures") {
      const ibEl=form.elements.namedItem("ib");
      const hasIndi=form.elements.namedItem("asset_source_indi")?.value==="ibkr";
      const hasFut=form.elements.namedItem("asset_source_futures")?.value==="ibkr";
      if(ibEl) ibEl.checked=hasIndi || hasFut;
    } else if(t?.name==="ib") {
      const indiSel=form.elements.namedItem("asset_source_indi");
      const futSel=form.elements.namedItem("asset_source_futures");
      if(!t.checked) {
        if(indiSel) indiSel.value="";
        if(futSel) futSel.value="";
      } else if(indiSel?.value==="" && futSel?.value==="") {
        if(indiSel) indiSel.value="ibkr";
        if(futSel) futSel.value="ibkr";
      }
    }
    suggestMini(form, t);
    syncCollectUi();
  };
  if(form.dataset.revision===s.revision) {
    renderAssetPanels(s, cfg, form);
    return;
  }
  const hadRevision=!!form.dataset.revision;
  if(!isFormDirty(form)) {
    form.dataset.revision=s.revision;
    form.reset();
    for(const input of form.elements) applyCollectControl(input);
    firstMiniDraft=cfg.mini_default_start ? {start:cfg.mini_default_start} : null;
    collectBaseline=computeCollectBaseline(form,cfg);
    syncCollectUi();
  } else {
    for(const input of form.elements) {
      const key=fieldKey(input);
      if(!key || input.type==="button" || input.type==="submit" || input.type==="file") continue;
      if(isFieldDirty(form,key) || input===document.activeElement) continue;
      applyCollectControl(input);
    }
    collectBaseline=computeCollectBaseline(form,cfg);
    syncCollectUi();
    if(hadRevision && (!activeSubmittingForm || activeSubmittingForm.id==="restore")) {
      conflictedForms.set(form,{serverRevision:s.revision});
      renderConflictBanner();
    } else if(hadRevision) {
      form.dataset.revision=s.revision;
    }
  }
  $("historyFolders").hidden=cfg.remote;
  $("historySaved").hidden=!cfg.remote;
  $("researchFolders").hidden=!!cfg.research_folders;
  $("researchSaved").hidden=!cfg.research_folders;
  $("marketRequestsFolders").hidden=!!cfg.market_requests_folders;
  $("marketRequestsSaved").hidden=!cfg.market_requests_folders;
  renderCollectPausedHint(form,cfg);
}
$("collectForm").onsubmit=event=>{
  event.preventDefault();
  const form=$("collectForm");
  if(guardConflict(form)) return;
  run(async()=>{
    const prevCfg=state?.production ? {...state.production} : null;
    try {
      const data=new FormData(form);
      const value=Object.fromEntries(data);
      const assetSources={
        option: String(value.asset_source_option || ""),
        indi: String(value.asset_source_indi || ""),
        equity: String(value.asset_source_equity || ""),
        futures: String(value.asset_source_futures || "")
      };
      delete value.asset_source_option;
      delete value.asset_source_indi;
      delete value.asset_source_equity;
      delete value.asset_source_futures;
      value.asset_sources=assetSources;

      for(const key of ["ib","vx","archive_ib","archive_theta","news_text","research_snapshot",
        "market_requests_enabled","market_requests_new_history","market_requests_feedback",
        "ib_indi_live","ib_indi_history","ib_futures_live","ib_futures_history",
        "databento","eq_daily"]) value[key]=data.has(key);

      // Keep flat toggles aligned with 4-class source selectors
      value.ib_indi_enabled=assetSources.indi==="ibkr";
      value.ib_futures_enabled=assetSources.futures==="ibkr";
      value.ib=value.ib || value.ib_indi_enabled || value.ib_futures_enabled;
      if(!value.ib) { value.ib_indi_enabled=false; value.ib_futures_enabled=false; }
      value.databento=assetSources.equity==="databento" && value.databento;
      if(assetSources.option==="") value.theta="off";

      // Indi & Futures date mapping
      value.ib_indi_history_start=String(value.ib_indi_start || "");
      value.ib_indi_history_end=String(value.ib_indi_end || "");
      value.ib_futures_history_start=String(value.ib_futures_start || "");
      value.ib_futures_history_end=String(value.ib_futures_end || "");
      delete value.ib_indi_start; delete value.ib_indi_end;
      delete value.ib_futures_start; delete value.ib_futures_end;

      // ThetaData 7-row independent item selection (live_trades never sets history dates!)
      const thetaItems={};
      for(const itemKey of Object.keys(THETA_ITEM_META)) {
        const el=form.elements.namedItem("theta_item_"+itemKey);
        thetaItems[itemKey]={ enabled: !!(el && !el.disabled && el.checked) };
        delete value["theta_item_"+itemKey];
      }
      value.theta_items=thetaItems;

      // Equity MINI 4-way + SUMMARY + separated Tick Trades / MBP-1
      const miniMode=String(value.eq_mini_mode || "off");
      value.eq_mini_mode=miniMode;
      value.eq_mini=miniMode!=="off";
      value.eq_live=miniMode==="live_only" || miniMode==="live_and_history";
      value.eq_mini_live_only=miniMode==="live_only";
      value.eq_mini_end_mode=String(value.eq_mini_end_mode || "continuous");
      value.eq_mini_end=value.eq_mini_end_mode==="fixed" ? String(value.eq_mini_end || "") : "";
      value.eq_daily_end_mode=String(value.eq_daily_end_mode || "continuous");
      value.eq_daily_end=value.eq_daily_end_mode==="fixed" ? String(value.eq_daily_end || "") : "";
      value.eq_tick_trades_mode=String(value.eq_tick_trades_mode || "off");
      value.eq_tick_mbp1_mode=String(value.eq_tick_mbp1_mode || "off");
      if(value.databento && (value.eq_tick_trades_mode==="history" || value.eq_tick_trades_mode==="live_and_history")) {
        throw makeFormError("market_grant",[{
          field:"eq_tick_trades_mode",
          label:COLLECT_FIELD_LABELS.eq_tick_trades_mode,
          reason:"当前适配器暂不支持历史逐笔/盘口回补（历史计划仅支持 OHLCV），请选择「关闭」或「仅实时」。"
        }]);
      }
      if(value.databento && (value.eq_tick_mbp1_mode==="history" || value.eq_tick_mbp1_mode==="live_and_history")) {
        throw makeFormError("market_grant",[{
          field:"eq_tick_mbp1_mode",
          label:COLLECT_FIELD_LABELS.eq_tick_mbp1_mode,
          reason:"当前适配器暂不支持历史逐笔/盘口回补（历史计划仅支持 OHLCV），请选择「关闭」或「仅实时」。"
        }]);
      }
      value.eq_l1=value.eq_tick_mbp1_mode==="live";
      if(value.databento && value.eq_l1 && !value.eq_live) {
        throw makeFormError("market_grant",[{
          field:"eq_tick_mbp1_mode",
          label:COLLECT_FIELD_LABELS.eq_tick_mbp1_mode,
          reason:"实时 MBP-1 依赖 MINI 实时分钟流，请先将 MINI 模式设为「仅实时」或「实时及历史」。"
        }]);
      }

      for(const key of ["market_requests_priority","market_requests_ttl_days"]) value[key]=Number(value[key]);
      if((value.market_requests_enabled||value.market_requests_feedback)&&!value.research_snapshot) {
        throw makeFormError("market_requests_grant",[{
          field:"research_snapshot",
          label:COLLECT_FIELD_LABELS.research_snapshot,
          reason:errors.market_requests_grant
        }]);
      }

      value.references_only=true;
      value.budget_gib=Number(value.budget_gib);
      const initial=state.production.initial_indexes?.length;
      value.indexes=value.ib?(initial?data.getAll("indexes"):state.production.indexes):[];
      value.vx=value.ib && (initial?data.has("vx"):state.production.vx);
      value.ib_lines=Number(value.ib_lines);
      value.ib_reserve=Number(value.ib_reserve);
      value.ib_futures=value.ib?state.production.ib_futures:[];
      value.cache=value.location==="mount"?value.cache.trim():value.location;
      delete value.location;
      const activeArchiveIb=value.ib && value.archive_ib;
      const activeArchiveTheta=value.theta!=="off" && value.archive_theta;
      if((value.databento||activeArchiveIb||activeArchiveTheta||value.macro_source||value.research_snapshot)&&!state.drive) {
        throw makeFormError("drive_config",[{
          field:"primary",
          label:"配置盘授权",
          reason:errors.drive_config
        }]);
      }
      const history=$("legacyHistory").files[0], remotes=$("legacyRemotes").files[0];
      activeSubmittingForm=form;
      let reply;
      try {
        if(history||remotes) {
          if(!history||!remotes||history.size+remotes.size>60000) {
            throw makeFormError("snapshot",[{
              field:"legacyHistory",
              label:COLLECT_FIELD_LABELS.legacyHistory,
              reason:errors.snapshot
            }]);
          }
          const restore={history:await history.text(), remotes:await remotes.text()};
          reply=await request("production",{value,restore});
        } else reply=await request("production",{value});
      } finally {
        activeSubmittingForm=null;
      }
      clearCollectErrors(form);
      const savedCfg=reply?.status?.production || state?.production || value;
      renderCollectPausedHint(form,savedCfg);
      const disabledSources=[];
      if(prevCfg?.theta && prevCfg.theta!=="off" && savedCfg.theta==="off") disabledSources.push("ThetaData");
      if(prevCfg?.ib && !savedCfg.ib) disabledSources.push("IBKR");
      if(prevCfg?.databento && !savedCfg.databento) disabledSources.push("Databento");
      if(disabledSources.length) {
        return "已停用 "+disabledSources.join("、")+"（以服务端回读为准）：相关采集、归档及依赖任务已暂停，原有归档选项、凭据、清单和历史数据已保留，其他已启用来源不受影响。";
      }
      return "采集与存储设置已保存，后台将自动应用最新配置。";
    } catch(err) {
      if(err?.message!=="auth" && err?.message!=="confirm") renderCollectError(form,err);
      throw err;
    }
  });
};
function renderMail(s) {
  $("smtpRow").hidden=!viaWeb || !s.mail;
  if (!viaWeb || !s.mail) return;
  const {test,current,cooling}=s.mail;
  const blocked=test==="unavailable", sending=test==="testing";
  text("smtpState",blocked?"需检查":current?"已设为主账号":s.smtp?"草稿已保存":"未配置");
  $("smtpState").classList.toggle("ok",current);
  text("smtpResult",({
    unavailable:"邮件配置文件无法读取，请先由运维核对。",
    testing:"正在发送测试邮件，请等待结果。",
    accepted:"邮件中继已接受测试邮件，请检查收件箱。",
    login_failed:"认证失败，请核对用户名和授权码。",
    tls_failed:"TLS 验证失败，请核对域名、证书和加密方式。",
    unreachable:"无法连接公网邮件中继，请核对域名和端口。",
    unconfirmed:"无法确认测试结果，请先检查收件箱再重试。",
  })[test] || (s.smtp && !current ? "草稿尚未通过测试。":""));
  $("smtpForm").querySelector("button").disabled=blocked || sending;
  $("smtpTest").disabled=blocked || !s.smtp || sending || cooling;
  text("smtpTest",cooling && !sending?"一分钟内仅可测试一次":"发送测试邮件");
  $("smtpApply").disabled=current || test!=="accepted";
}
function render(s) {
  renderMail(s);
  globalThis.renderResearch?.(s.researchV4);
  renderCollection(s);
  if(!state && location.hash==="#channels") panel("channels");
  state=s;
  renderChannels(s);
  const legacyMode=s.legacyMode ?? s.mode;
  const live = legacyMode==="live", running=s.signals || s.orders;
  $("login").hidden=true;
  $("console").hidden=$("logout").hidden=false;
  const ib=s.source==="ib" && ["live","paper"].includes(s.mode);
  text("source",s.source==="ib"?(s.ibFeedRetired?"IB · 旧版已停用":s.localFeed?"IB · 策略专用":"IB · 实时源"):"Replay · 回放");
  const configured=Object.entries(s.channels).filter(([,c])=>c.configured).map(([name])=>channelNames[name]);
  text("mode",configured.join(" · ") || (s.ibkr?"仅旧版凭据":"未配置"));
  const readers=Object.values(s.channels).filter(c=>["watch","execute"].includes(c.worker?.mode));
  if(readers.length) {
    text("source","按账户绑定监听");
  }
  const writers=Object.entries(s.channels).filter(([,c])=>(c.executing ?? (c.worker?.mode==="execute"))).map(([name])=>name.toUpperCase());
  const authorizedChannels=Object.entries(s.channels).filter(([,c])=>c.authorizationEnabled).map(([name])=>name.toUpperCase());
  text("signals",readers.length?readers.length+" 个通道监听中":s.signals?(s.following?"决策心跳正常":"等待决策心跳"):"已停止");
  text("orders",writers.length?writers.join(" · ")+" 执行中":authorizedChannels.length?authorizedChannels.join(" · ")+" 已授权（已阻断）":s.orders?(live?"Live · 已启动":"Paper · 已启动"):"已关闭");
  const active=Object.entries(s.channels).filter(([,c])=>c.executing || c.armed)
    .map(([name,c])=>name.toUpperCase()+(c.simulated?" 回放演练":c.authorizationMode==="persistent"?" 持久交易授权已开启（执行中）":" 本机已许可"));
  if(s.orders) active.unshift(live?"Live 真实委托已启动":"Paper 模拟委托已启动");
  $("activeOrders").hidden=!active.length;
  text("orderAlert",active.join(" · "));
  for(const id of ["ibkr","theta"]) {
    setStateBadge($(id), s[id] ? "凭据已保存" : "未配置", s[id] ? "ok" : "neutral");
  }
  setStateBadge($("eqKey"), s.databento ? "凭据已保存" : "未配置", s.databento ? "ok" : "neutral");
  for(const id of ["drive","selected"]) {
    setStateBadge($(id), s[id] ? "已保存" : "未配置", s[id] ? "ok" : "neutral");
  }
  $("sourceRow").hidden=!s.localFeed;
  $("marketGateway").hidden=!!s.marketChannel || !s.ibkr;
  const managed=!["external","stopped"].includes(s.gateway);
  $("strategySource").disabled=running || managed || !s.localFeed;
  text("gatewayState",({external:"外部管理",stopped:"本页未启动",startup:"等待登录",ready:"已就绪",
    waiting_for_2fa:"等待手机验证",needs_attention:"需检查",backoff:"等待重试"})[s.gateway] || "待核实");
  $("gatewayControl").hidden=s.gateway==="external";
  text("gatewayHelp",s.gateway==="external" && s.production ?
    "正在准备受管只读网关，请稍后刷新状态。" : s.gateway==="external" ?
    "当前使用外部只读网关；如需由本机托管，请联系运维启用受管网关。" :
    "登录后请在手机确认二次验证。此处仅管理本页启动的只读网关。");
  const retry=["needs_attention","waiting_for_2fa"].includes(s.gateway);
  text("gatewayLogin",retry?"确认后重新登录":"登录只读网关");
  $("gatewayLogin").disabled=!(ib || (s.production?.ib && ["paper","live"].includes(s.mode))) || running || (managed && !retry);
  $("gatewayStop").disabled=running || !managed;
  const info = s.summary, limits = info?.limits;
  $("planInfo").hidden=!info;
  text("planDigest",info?.plan || "");
  text("target",info?.target || "");
  text("risk",limits ? "合约 "+limits.con_id+"。最多 "+limits.max_shares+" 股，单笔上限 "+limits.max_order_usd+
    " 美元。每个交易时段最多买入 "+limits.max_session_buys+" 次，合计不超过 "+
    limits.max_session_buy_usd+" 美元。允许偏差 "+limits.max_deviation_bps+" bps，信号有效期 "+
    limits.max_signal_age_seconds+" 秒。" : "旧计划未设委托限额。");
  $("syncMode").hidden=s.manualSync;
  text("syncMode",s.manualSync ? "" : errors.sync_mode);
  $("pull").disabled=!s.manualSync || !s.library || running || !ib;
  $("stop").disabled=!running && !s.auto;
  $("stopOrders").disabled=!active.length;
  $("sdk").disabled=s.sdk || running;
  text("sdk",s.sdk?"执行 SDK 已安装":"安装锁定版执行 SDK");
  $("reconcile").disabled=s.source!=="ib" || !channelNames[legacyMode] || !s.sdk || !limits || s.orders || writers.length>0;
  text("reconcile","仅对账"+(channelNames[legacyMode]?" · "+channelNames[legacyMode]:""));
  text("strategyInfo", s.failure ? formatUserError(s.failure) : "旧单账户计划仅供核对和停用。请在「双通道与停单」管理 Paper、Live 账户。");
  for(const id of ["thetaForm","eqForm","connect","restore","backup","libraryForm"]) {
    $(id).querySelector("button").disabled=running;
  }
  $("reload").disabled=!s.drive || running;
  $("libraryForm").querySelector("button").disabled=running || !s.manualSync;
  $("restore").querySelector("button").disabled=running || active.length>0;
  $("legacySignals").hidden=!running && !s.auto;
  $("legacyOrders").hidden=!info && !running;
  $("stopOrders").hidden=!s.orders;
  $("legacyPlan").hidden=!info && !s.manualSync;
  if(!viaWeb) {
    $("legacyBroker").hidden=!!s.marketChannel || !s.ibkr || !info;
    $("broker").querySelector("button").disabled=running || managed || $("legacyBroker").hidden;
    $("retiredControls").hidden=!info;
  }
  renderMigration(s, running);
  renderDiscoveredLibrary(s);
}
const AGE_SECRET_KEY_PATTERN = /age-secret-key-1/i;
function isAgeSecretKeyText(value) {
  return typeof value === "string" && AGE_SECRET_KEY_PATTERN.test(value);
}
function renderListItems(el, items, emptyText) {
  if (!el) return;
  const list = Array.isArray(items) && items.length ? items : [emptyText];
  el.replaceChildren(...list.map(item => {
    const li = document.createElement("li");
    li.textContent = sanitizeDisplayReason(item, String(item));
    return li;
  }));
}
function renderTakeoverReport(report) {
  const box = $("takeoverReportBox");
  if (!box) return;
  if (!report) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  renderListItems($("takeoverRestored"), report.restored, "暂无已恢复项");
  renderListItems($("takeoverPending"), report.pending_verification, "无待验证项");
  renderListItems($("takeoverBlocked"), report.blocked_reasons, "无阻断项");
}
const AGE_ACTIVE_WRITER_MESSAGE = "检测到旧生产机仍在写入，当前保持只读预览，请先停止旧机后再刷新预览";
function isActiveWriterState(obj) {
  if (!obj || typeof obj !== "object") return false;
  const st = obj.state || obj.migration_state || obj.syncState || obj.error || "";
  if (st === "preview_only_old_writer_active" || st === "old_writer_active_or_unconfirmed" || st === "old_writer_still_active") return true;
  if (obj.old_writer_active === true) return true;
  if (obj.active_writer && typeof obj.active_writer === "object" && obj.active_writer.active === true) return true;
  return false;
}
function setAgeActiveWriterBlocked(blocked, running = false) {
  const alertEl = $("ageActiveWriterNotice");
  if (alertEl) {
    alertEl.hidden = !blocked;
    text("ageActiveWriterNotice", blocked ? AGE_ACTIVE_WRITER_MESSAGE : "");
  }
  if ($("ageUnlockSubmit")) $("ageUnlockSubmit").disabled = !!(blocked || running);
  if ($("ageConfirmOverwriteBtn")) $("ageConfirmOverwriteBtn").disabled = !!(blocked || running);
}
const AGE_SYNC_LABELS = {
  idle: "未同步",
  pending_sync: "待同步",
  uploaded_verified: "已上传并校验",
  active: "已生效",
  conflict: "冲突待核对",
  blocked_migration_unlock_required: "远端已有待接管备份，请先解锁并恢复后再写入",
  preview_only_old_writer_active: "检测到旧生产机仍在写入，当前保持只读预览",
  failed: "同步失败"
};
const AGE_VERIFY_LABELS = {
  unverified: "未校验",
  ciphertext_verified: "密文已校验",
  decrypt_restore_verified: "实际解密恢复已验证"
};
function renderMigration(s, running) {
  const m = s.migration;
  const exportBtn = $("exportDriveBtn");
  if (exportBtn) exportBtn.disabled = !s.drive || running;
  const notice = $("driveMigrationNotice");
  const confirmRootBtn = $("confirmCommonRootBtn");
  if (notice && m) {
    const msgs = [];
    if (m.oauthStatus === "revoked") msgs.push("检测到 Google Drive 授权已过期或被撤销，请重新导入有效连接修复（无需重填业务配置）。");
    else if (m.oauthStatus === "denied") msgs.push("检测到 Google Drive 子目录权限不足，请检查权限范围。");
    if (m.rootConfirmationRequired) {
      const rootMap = {
        setup_root_config_only: "当前连接仅指向旧版配置目录，请确认一次共同根目录（不会自动扩大权限）。",
        setup_root_data_only: "当前连接仅指向旧版数据目录，请确认一次共同根目录（不会自动扩大权限）。",
        setup_root_ambiguous: "检测到 Google Drive 根目录结构存在歧义，请确认共同根目录。"
      };
      msgs.push(rootMap[m.rootNotice] || "请确认 Google Drive 共同根目录。");
    }
    notice.hidden = msgs.length === 0;
    notice.textContent = msgs.join(" ");
  }
  if (confirmRootBtn && m) {
    confirmRootBtn.hidden = !m.rootConfirmationRequired;
    confirmRootBtn.disabled = running;
  }
  const panelEl = $("ageMigrationPanel");
  if (!panelEl || !m) return;
  const mode = m.pageMode || "first_bind";
  if ($("ageFirstBindBox")) $("ageFirstBindBox").hidden = mode !== "first_bind";
  if ($("ageBoundBox")) $("ageBoundBox").hidden = mode !== "bound_auto_backup";
  if ($("ageUnlockBox")) $("ageUnlockBox").hidden = mode !== "unlock_restore";
  if ($("ageRotateKeyRow")) $("ageRotateKeyRow").hidden = viaWeb;
  if ($("ageFingerprint")) text("ageFingerprint", m.recipientFingerprint || "—");
  if ($("ageLastSync")) text("ageLastSync", m.lastSyncedAt || "尚未同步");
  if ($("ageSyncState")) {
    const label = AGE_SYNC_LABELS[m.syncState] || "待核实";
    text("ageSyncState", label);
    $("ageSyncState").className = "state " + (m.syncState === "active" ? "ok" : m.syncState === "conflict" || m.syncState === "failed" || m.syncState === "preview_only_old_writer_active" ? "bad" : "");
  }
  if ($("ageVerifyState")) text("ageVerifyState", AGE_VERIFY_LABELS[m.verificationState] || "未校验");
  if ($("agePendingSyncNote")) {
    if (m.hasPendingSync) {
      text("agePendingSyncNote", "存在待续传修订：" + (m.pendingSyncRevision || "—") + "（状态：" + (AGE_SYNC_LABELS[m.pendingSyncState] || "待同步") + "）。网络恢复后可重试，不会覆盖较新修订。");
    } else if (m.lastSyncError) {
      text("agePendingSyncNote", "上次同步异常：" + formatUserError(m.lastSyncError));
    } else if (m.lastCommittedRevision) {
      text("agePendingSyncNote", "当前已生效修订：" + m.lastCommittedRevision + "（第 " + m.generation + " 代）。");
    } else {
      text("agePendingSyncNote", "保存凭据、采集参数或研究预算设置后将自动加密备份并校验。");
    }
  }
  if ($("ageRetrySyncBtn")) $("ageRetrySyncBtn").disabled = !s.drive || running;
  if ($("takeoverVerifyBtn")) $("takeoverVerifyBtn").disabled = running;
  const activeWriterBlocked = isActiveWriterState(s.driveFormatMigration) || isActiveWriterState(m);
  setAgeActiveWriterBlocked(activeWriterBlocked, running);
  if ($("plainRestoredSummary")) {
    const pr = m.plainRestored;
    if (pr) {
      const budget = pr.storage_budget ? pr.storage_budget.budget_gib + " GiB" : "—";
      text("plainRestoredSummary", "已自动恢复普通配置（修订 " + (pr.revision || "—") + "）：风控规则 " + (pr.risk_rules_count ?? 0) + " 项、策略绑定 " + (pr.strategy_bindings_count ?? 0) + " 项、存储预算 " + budget + "、研究目录映射与通知规则。不含任何敏感凭据。");
    } else {
      text("plainRestoredSummary", "连接 Google Drive 后自动读取普通配置（风控、策略绑定、存储预算、研究目录映射与通知规则）。");
    }
  }
  renderListItems($("pendingUnlockSummary"), [
    "IBKR Paper / Live 通道凭据与只读行情通道",
    "Databento / ThetaData API Key 与邮件通知草稿",
    "四类资产采集参数（含固定截止日、持续更新与关闭项）",
    "研究调度预算与并发设置（CU 预算上限、低余额阈值与最大并发）"
  ], "无待解锁项");
  const missingBox = $("missingSnapshotBox");
  if (missingBox) {
    const rep = m.missingSnapshotReport;
    missingBox.hidden = !(m.remoteProbed && !m.remoteHasSnapshot && rep);
    if (rep) {
      if ($("missingSnapshotNote")) text("missingSnapshotNote", sanitizeDisplayReason(rep.note, "远端未发现加密快照，以下项目需重新配置。"));
      renderListItems($("missingSnapshotList"), rep.unrestorable_items, "无");
    }
  }
  renderTakeoverReport(m.takeoverReport);
}
function renderDiscoveredLibrary(s) {
  const lib = s.strategyLibrary;
  if (!$("discoveredLibraryBox") || !lib) return;
  const sourceLabels = {
    discovered: "已从 Google Drive 自动发现",
    dedicated: "已绑定独立策略库连接",
    none: "未连接"
  };
  const syncLabels = {
    discovered_from_drive: "已自动发现（默认只读）",
    manual_readonly: "手工只读拉取模式",
    managed_sync: "后台受管同步",
    unconfigured: "未配置"
  };
  if ($("discoveredLibraryBadge")) {
    text("discoveredLibraryBadge", sourceLabels[lib.source] || "未连接");
    $("discoveredLibraryBadge").className = "state " + (lib.source === "none" ? "" : "ok");
  }
  if ($("discoveredLibraryDetail")) {
    text("discoveredLibraryDetail",
      "版本：" + (lib.version || "未检测到已发布版本")
      + " · 同步状态：" + (syncLabels[lib.syncStatus] || "待核实")
      + " · 最近只读拉取：" + (lib.lastPullResult === "ok" ? "成功" : "尚未执行")
      + " · 交易授权：否（导入策略不等于授权交易）");
  }
}
function confirmSensitive() {
  const dialog=$("reconfirm"), form=$("reconfirmForm");
  return new Promise((resolve,reject)=>{
    form.reset();
    dialog.returnValue="";
    dialog.onclose=()=>{
      const key=form.elements.namedItem("key").value;
      form.reset();
      if (dialog.returnValue==="confirm" && key && session) resolve(key);
      else reject(new Error("confirm"));
    };
    $("cancelConfirm").onclick=()=>dialog.close();
    dialog.showModal();
  });
}
const sensitive = new Set(["ibkr-channel","databento","theta","production","market-intent","market-permission","catalog-restore","catalog-sync","external-source-toggle","migrate-history-plaintext","drive","drive-export","age-bind","age-rotate","age-unlock-apply","plain-config-save","library","restore","remove-credential"]);
async function syncStatusAfterConflict(conflictForm) {
  if(!session || closingAttempt) return;
  const auth=session;
  try {
    const res=await fetch(viaWeb?"./action":"/api",{method:"POST",credentials:viaWeb?"same-origin":"omit",cache:"no-store",redirect:"error",
      headers:{"Content-Type":"application/json","X-Fertile-Background-Poll":"1",
        ...(viaWeb?{"X-CSRF-Token":auth}:{Authorization:"Bearer "+auth})},
      body:JSON.stringify({action:"status",args:{},revision:state?.revision ?? ""})});
    if(auth!==session || closingAttempt) return;
    if(res.status===401 || (viaWeb && res.status===403)) { lock("auth"); return; }
    if(!res.ok) return;
    const body=await res.json();
    if(auth!==session || closingAttempt) return;
    syncExpiryFromResponse(res,body,{isActive:false});
    if(body.status) {
      markConflictedDirtyForms(body.status.revision);
      if(conflictForm && !READONLY_FORMS.has(conflictForm.id)) {
        conflictedForms.set(conflictForm,{serverRevision:body.status.revision});
      }
      render(body.status);
      renderConflictBanner();
    }
  } catch { /* Preserve user inputs and existing conflict banner on transient network errors. */ }
}
async function request(action,args={},auth=session,signal,options={}) {
  const background=!!options.background;
  const userAction=!background && (options.userAction || (action!=="status" && action!=="research-status" && action!=="login" && action!=="logout"));
  const payload={action,args,revision:state?.revision ?? ""};
  if(viaWeb) {
    if(!session || auth!==session) throw new Error("auth");
    if(sensitive.has(action)) payload.confirmation=await confirmSensitive();
  }
  let result;
  try {
    result=await fetch(viaWeb?"./action":"/api",{method:"POST",credentials:viaWeb?"same-origin":"omit",cache:"no-store",redirect:"error",signal,
      headers:{"Content-Type":"application/json",
        ...(viaWeb?{"X-CSRF-Token":auth}:{Authorization:"Bearer "+auth}),
        ...(background?{"X-Fertile-Background-Poll":"1"}:{}),
        ...(userAction?{"X-Fertile-User-Action":"1"}:{})},
      body:JSON.stringify(payload)});
  } catch(fetchErr) {
    if(signal?.aborted) throw fetchErr;
    throw new Error("network");
  }
  let body={};
  try { body=await result.json(); } catch { body={}; }
  if(signal?.aborted || (action!=="login" && auth!==session)) throw new Error("auth");
  if(!result.ok) {
    if(result.status===401 || (viaWeb && result.status===403)) {
      lock("auth");
      throw new Error("auth");
    }
    if(body.error==="changed" && activeSubmittingForm) {
      const targetForm=activeSubmittingForm;
      if(!READONLY_FORMS.has(targetForm.id)) {
        conflictedForms.set(targetForm,{serverRevision:state?.revision ?? ""});
        renderConflictBanner();
      }
      await syncStatusAfterConflict(targetForm);
    }
    const err=new Error(body.error || "unknown_error");
    const traceId=extractSafeTraceId(body,result.headers);
    if(traceId) err.traceId=traceId;
    if(Array.isArray(body.details)) err.details=body.details;
    if(Array.isArray(body.fields)) err.fields=body.fields;
    if(body.current_state && typeof body.current_state==="object") err.currentState=body.current_state;
    throw err;
  }
  if(action==="login") {
    session=body.session;
    syncExpiryFromResponse(result,body,{isActive:true});
  } else if(action!=="logout") {
    syncExpiryFromResponse(result,body,{isActive:!background});
  }
  if(action==="status" && state && body.status.revision!==state.revision) {
    const hadConflict=markConflictedDirtyForms(body.status.revision);
    if(!isFormDirty($("restore"))) {
      $("snapshots").replaceChildren(new Option("配置已更改，请重新查找快照",""));
    }
    render(body.status);
    if(hadConflict) throw new Error("changed");
    return body;
  }
  if(activeSubmittingForm && activeSubmittingForm.id!=="marketChannelForm" && !["status","preview","list"].includes(action)) {
    dirtyForms.delete(activeSubmittingForm);
    conflictedForms.delete(activeSubmittingForm);
    renderConflictBanner();
  }
  if(body.status) render(body.status);
  if(body.snapshots) {
    $("snapshots").replaceChildren(...body.snapshots.map(name => new Option(
      name.slice(11,27).replace(/^(....)(..)(..)T(..)(..)(..)Z$/,"$1-$2-$3 $4:$5:$6")+" · "+name.slice(-10,-4),name)));
    if(!body.snapshots.length) $("snapshots").add(new Option("此目录还没有配置快照",""));
  }
  return body;
}
// A refresh cannot consume an operator's stop click or repopulate a locked page.
async function refresh(quiet) {
  if(!session || busy || polling) return;
  const controller=new AbortController();
  polling=controller;
  try {
    await request("status",{},session,controller.signal,quiet?{background:true}:{userAction:true});
    if(!quiet) message("状态已更新");
  } catch(e) {
    if(!controller.signal.aborted || e.message==="auth") message(formatUserError(e),true);
  } finally {
    if(polling===controller) polling=null;
  }
}
async function run(task) {
  if(busy) { message("上次操作尚未结束，本次操作未提交。请核对状态。",true); return; }
  polling?.abort();
  busy=true;
  message("正在处理，请稍候…");
  try {
    const result=await task();
    message(result || "");
  } catch(e) {
    message(formatUserError(e),true);
  } finally { busy=false; }
}
function submit(id,task) {
  $(id).onsubmit=(e)=>{
    e.preventDefault();
    const form=$(id);
    if(id==="auth") {
      run(async()=>{
        const data=new FormData(form);
        form.reset();
        return task(data);
      });
      return;
    }
    if(guardConflict(form)) return;
    run(async()=>{
      const data=new FormData(form);
      activeSubmittingForm=form;
      let result;
      try {
        result=await task(data);
      } finally {
        activeSubmittingForm=null;
      }
      if(result!==undefined) clearFormState(form);
      return result;
    });
  };
}
function click(id,task) { $(id).onclick=()=>run(task); }
if ($("migrateHistory")) click("migrateHistory",async()=>{
  if ($("historyMigrationPanel").hidden) return;
  const target=$("historyMigrationTarget").value.trim();
  if (!confirm("将旧行情复制到"+(target || "主盘的历史目录")+"，以明文保存。校验通过后切换，保留旧库。确认继续？")) return;
  const res=await request("migrate-history-plaintext",target ? {target_primary:target} : {});
  const switched=res.migration?.switched===true;
  let message=switched ? "已校验并切换至明文目录，旧库已保留。" : "尚未切换，仍使用旧库。请检查目标目录后重试。";
  if (switched) {
    $("historyMigrationTarget").value="";
    const sync=res.migration.config_sync;
    if (sync?.synced) message+="新配置已同步。换机前请先停止旧机写入。";
    else if (sync?.state==="pending_sync") message+="配置待同步，联网后会重试。请先不要换机。";
    else if (sync?.state==="recipient_unbound") message+="换机前请先绑定备份公钥并同步配置。";
    else message+="配置尚未同步，请在「备份与恢复」中检查后再换机。";
  }
  text("historyMigrationResult",message);
  return message;
});
async function file(data,key,limit=32768) {
  const value=data.get(key);
  if(!value || value.size>limit) throw new Error("invalid");
  return value.text();
}
$("conflictReload").onclick=()=>{
  noteUserActivity();
  for(const form of Array.from(conflictedForms.keys())) {
    dirtyForms.delete(form);
    conflictedForms.delete(form);
    if(form.id==="collectForm") {
      clearCollectErrors(form);
      delete form.dataset.revision;
      if(state) renderCollection(state);
    } else if(form.id==="marketChannelForm") {
      if(state) renderMarketChannel(state);
    } else {
      form.reset();
      for(const el of form.elements) {
        if(el.type==="password" || el.type==="file") el.value="";
      }
      if(form.id==="stopFence") updateFenceFields();
    }
  }
  if(!isFormDirty($("restore")) && state?.drive) {
    $("snapshots").replaceChildren(new Option("配置已更改，请重新查找快照",""));
  }
  renderConflictBanner();
  message("已放弃本地修改并加载最新服务端配置");
};
$("conflictKeep").onclick=()=>{
  noteUserActivity();
  for(const form of Array.from(conflictedForms.keys())) {
    conflictedForms.delete(form);
    if(form.id==="collectForm" && state) form.dataset.revision=state.revision;
  }
  renderConflictBanner();
  message("已确认基于最新配置继续，请重新点击保存按钮提交。");
};
function isConsoleInteraction(target) {
  if(!target || typeof target.closest!=="function") return false;
  if(target.closest("#logout") || target.closest("#login")) return false;
  return !!(target.closest("#console") || target.closest("header") || target.closest("#reconfirm"));
}
document.addEventListener("input",event=>{
  const target=event.target;
  if(target?.form && isManagedForm(target.form)) {
    syncFormDirty(target.form);
    if(target.form.id==="collectForm") {
      clearCollectFieldError(target);
      renderCollectPausedHint(target.form,state?.production);
      if(target.name==="budget_gib" && state?.production) renderStorageSync(state,state.production,target.form);
    }
  }
  if(isConsoleInteraction(target)) noteUserActivity();
});
document.addEventListener("change",event=>{
  const target=event.target;
  if(target?.form && isManagedForm(target.form)) {
    syncFormDirty(target.form);
    if(target.form.id==="collectForm") {
      clearCollectFieldError(target);
      renderCollectPausedHint(target.form,state?.production);
      if(target.name==="budget_gib" && state?.production) renderStorageSync(state,state.production,target.form);
    }
  }
  if(isConsoleInteraction(target)) noteUserActivity();
});
for(const eventName of ["keydown","click","pointerdown"]) {
  document.addEventListener(eventName,event=>{
    if(isConsoleInteraction(event.target)) noteUserActivity();
  });
}
document.addEventListener("visibilitychange",()=>{
  if(document.visibilityState==="visible" && session && sessionExpiresAt && Date.now()>=sessionExpiresAt) {
    lock("auth");
  }
});
for (const b of document.querySelectorAll("[data-tab]")) b.onclick=()=>panel(b.dataset.tab);
$("openChannels").onclick=()=>panel("channels");
window.addEventListener("hashchange",()=>{
  if(state && location.hash==="#channels") panel("channels");
});
submit("auth",async data=>{
  const body=await request("login",{},data.get("key"));
  session=body.session;
  if(state.drive && !state.signals) await request("list",{},session,undefined,{background:true});
});
if(viaWeb) $("logout").onclick=webLogout;
else click("logout",async()=>{try{await request("logout");}finally{lock();}});
$("refresh").onclick=()=>refresh(false);
submit("connect",async data=>{
  const res=await request("drive",{profile:await file(data,"profile",65536)});
  panel("history");
  if(res?.migrationProbe?.has_age_snapshot) {
    return "第一步完成：已接入 Google Drive 并自动恢复普通配置；请在下方输入一次 age 私钥解锁凭据与运行参数。";
  }
  return "已连接配置盘并完成远端探测";
});
if($("exportDriveBtn")) {
  click("exportDriveBtn",async()=>{
    const args=viaWeb ? {} : {key:await confirmSensitive()};
    const res=await request("drive-export",args);
    const jsonText=JSON.stringify(res.export,null,2);
    if(typeof Blob==="function" && typeof URL?.createObjectURL==="function") {
      const blob=new Blob([jsonText],{type:"application/json"});
      const href=URL.createObjectURL(blob);
      const a=document.createElement("a");
      a.href=href;
      a.download="fertile-rclone-migration.v1.json";
      document.body?.append?.(a);
      a.click?.();
      a.remove?.();
      setTimeout(()=>URL.revokeObjectURL(href),1000);
    }
    return "已导出当前 rclone 配置 JSON（含 Drive 刷新令牌，请单独安全保管，切勿上传至公共位置或聊天）。";
  });
}
if($("confirmCommonRootBtn")) {
  click("confirmCommonRootBtn",async()=>{
    await request("drive-confirm-root",{confirmed:true});
    return "已确认共同根目录，未擅自扩大权限。";
  });
}
function interceptSecretKeyInPublicField(inputEl,alertEl) {
  if(!inputEl) return false;
  if(!isAgeSecretKeyText(inputEl.value)) return false;
  inputEl.value="";
  if(alertEl) {
    alertEl.hidden=false;
    alertEl.textContent=errors.age_secret_key_rejected;
  }
  message(errors.age_secret_key_rejected,true);
  return true;
}
for(const inputId of ["ageRecipientInput","ageRotateInput"]) {
  const el=$(inputId);
  if(el) {
    el.addEventListener("input",()=>interceptSecretKeyInPublicField(el,$("ageSecretKeyAlert")));
    el.addEventListener("paste",()=>setTimeout(()=>interceptSecretKeyInPublicField(el,$("ageSecretKeyAlert")),0));
  }
}
if($("ageBindForm")) {
  submit("ageBindForm",async data=>{
    const input=$("ageRecipientInput");
    const raw=String(data.get("recipient") || "").trim();
    if(isAgeSecretKeyText(raw)) {
      if(input) input.value="";
      if($("ageSecretKeyAlert")) {
        $("ageSecretKeyAlert").hidden=false;
        text("ageSecretKeyAlert",errors.age_secret_key_rejected);
      }
      throw new Error("age_secret_key_rejected");
    }
    if($("ageSecretKeyAlert")) $("ageSecretKeyAlert").hidden=true;
    await request("age-bind",{recipient:raw});
    if(input) input.value="";
    return "已绑定 age 公钥并启用自动备份（请离线安全保管对应私钥）。";
  });
}
if($("ageRotateForm")) {
  submit("ageRotateForm",async data=>{
    const input=$("ageRotateInput");
    const raw=String(data.get("recipient") || "").trim();
    if(isAgeSecretKeyText(raw)) {
      if(input) input.value="";
      throw new Error("age_secret_key_rejected");
    }
    const args={recipient:raw,confirm:data.has("confirm")};
    if(!viaWeb) args.key=String(data.get("key") || "");
    await request("age-rotate",args);
    if(input) input.value="";
    return "已更换 age 公钥并重新同步加密快照。";
  });
}
if($("ageRetrySyncBtn")) {
  click("ageRetrySyncBtn",async()=>{
    const res=await request("age-retry-sync",{});
    if(res?.sync?.synced) return "同步并远端回读校验通过。";
    return "同步尚未完成（状态："+(AGE_SYNC_LABELS[res?.sync?.state] || "待同步")+"），已保留上一可用版本。";
  });
}
if($("takeoverVerifyBtn")) {
  click("takeoverVerifyBtn",async()=>{
    const res=await request("takeover-verify",{});
    if(res?.takeover) renderTakeoverReport(res.takeover);
    return "接管状态核验已更新（实盘交易保持阻断直至人工完成对账与授权）。";
  });
}
function finishUnlockDisplay(unlock) {
  pendingUnlockTicket=null;
  if($("ageDiffPreviewBox")) $("ageDiffPreviewBox").hidden=true;
  if($("ageIdentityInput")) $("ageIdentityInput").value="";
  if($("ageConfirmTakeoverIsolated")) $("ageConfirmTakeoverIsolated").checked=false;
  setAgeActiveWriterBlocked(false, false);
  if(unlock?.derived_recipient && $("derivedPubkeyBox") && $("derivedPubkeyValue")) {
    $("derivedPubkeyBox").hidden=false;
    text("derivedPubkeyValue",unlock.derived_recipient);
  }
  if(unlock?.takeover) renderTakeoverReport(unlock.takeover);
}
async function applyAgeUnlock(ticket, confirmOverwrite) {
  if($("ageConfirmTakeoverIsolated")?.checked !== true) {
    throw new Error("takeover_isolation_confirmation_required");
  }
  try {
    return await request("age-unlock-apply",{
      ticket,
      confirm_overwrite:!!confirmOverwrite,
      confirm_takeover_isolated:true
    });
  } catch(err) {
    if(isActiveWriterState({ error: err?.message, ...(err?.currentState || {}) })) {
      setAgeActiveWriterBlocked(true, false);
    }
    throw err;
  }
}
function formatDiffValue(val) {
  if(val === null || val === undefined || val === "") return "未设置";
  if(val === true) return "开启";
  if(val === false) return "关闭";
  if(typeof val === "string") return val;
  if(typeof val === "number") return String(val);
  return JSON.stringify(val);
}
if($("ageUnlockForm")) {
  submit("ageUnlockForm",async data=>{
    const identity=String(data.get("identity") || "");
    if($("ageIdentityInput")) $("ageIdentityInput").value="";
    const previewRes=await request("age-unlock-preview",{identity});
    const preview=previewRes?.preview;
    const activeWriter=isActiveWriterState(preview) || isActiveWriterState(previewRes?.driveFormatMigration) || isActiveWriterState(previewRes?.status?.driveFormatMigration);
    if(preview?.existing_config_present) {
      pendingUnlockTicket=activeWriter ? null : preview.ticket;
      if($("ageDiffPreviewBox")) $("ageDiffPreviewBox").hidden=false;
      if($("ageDiffPreview")) {
        const lines=(preview.diff || []).map(d=>formatFieldLabel(d.field)+": 本机 "+formatDiffValue(d.local)+" → 远端 "+formatDiffValue(d.incoming));
        text("ageDiffPreview",lines.length ? lines.join("\n") : "本机已有配置，确认后将应用远端快照。");
      }
      if(activeWriter) {
        setAgeActiveWriterBlocked(true, false);
        throw new Error("preview_only_old_writer_active");
      }
      return "检测到本机已有配置，请核对上方差异预览、勾选确认旧机已停止写入并点击「确认以远端快照覆盖本机」。";
    }
    if(activeWriter) {
      setAgeActiveWriterBlocked(true, false);
      throw new Error("preview_only_old_writer_active");
    }
    const res=await applyAgeUnlock(preview.ticket, false);
    finishUnlockDisplay(res?.unlock);
    return "第二步完成：已解锁并恢复凭据、采集参数与研究预算设置，已自动沿用对应公钥继续备份。实盘交易与研究派单保持关闭待核验。";
  });
}
if($("ageConfirmOverwriteBtn")) {
  click("ageConfirmOverwriteBtn",async()=>{
    if(!pendingUnlockTicket) throw new Error("changed");
    const ticket=pendingUnlockTicket;
    const res=await applyAgeUnlock(ticket, true);
    finishUnlockDisplay(res?.unlock);
    return "已确认覆盖并完成恢复，实盘交易与研究派单保持关闭待核验。";
  });
}
if($("ageCancelOverwriteBtn")) {
  $("ageCancelOverwriteBtn").onclick=()=>{
    pendingUnlockTicket=null;
    if($("ageDiffPreviewBox")) $("ageDiffPreviewBox").hidden=true;
    if($("ageConfirmTakeoverIsolated")) $("ageConfirmTakeoverIsolated").checked=false;
    message("已取消覆盖，保留本机现有配置与第一步已恢复内容。");
  };
}
if($("copyDerivedPubkeyBtn")) {
  $("copyDerivedPubkeyBtn").onclick=async()=>{
    const val=$("derivedPubkeyValue")?.textContent || "";
    if(val && navigator?.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(val); message("已复制 age 公钥"); return; } catch {}
    }
    message("请手动复制上方显示的 age 公钥。");
  };
}
submit("eqForm",async data=>{
  await request("databento",{value:data.get("key")});
  return "凭据已保存。请到「采集与存储」开启对应采集并核对运行与收数状态。";
});
submit("smtpForm",async data=>{
  const account=Object.fromEntries(data);
  account.port=account.tls==="implicit"?465:587;
  await request("production",{smtp:{operation:"save",account}});
  return "SMTP 草稿已保存，尚未发信。";
});
click("smtpTest",async()=>{
  await request("production",{smtp:{operation:"test"}});
  return "已提交一次测试，请查看 SMTP 测试结果。";
});
click("smtpApply",async()=>{
  await request("production",{smtp:{operation:"apply"}});
  return "已设为邮件通知主账号。";
});
click("sourceKeys",async()=>panel("connections"));
if($("marketQueryReset")) {
  $("marketQueryReset").onclick=()=>{
    const form=$("marketQuery");
    if(!form) return;
    noteUserActivity();
    const sym=form.elements.namedItem("symbol");
    const asset=form.elements.namedItem("asset");
    const use=form.elements.namedItem("use");
    if(sym) sym.value="";
    if(asset) asset.value="equity";
    if(use) use.value="history";
    syncMarketQueryDefaults(state?.production,{force:true});
    dirtyForms.delete(form);
    $("marketResult").replaceChildren();
    sym?.focus?.();
  };
}
$("marketQuery").onsubmit=event=>{
  event.preventDefault();
  const query=Object.fromEntries(new FormData(event.currentTarget));
  query.symbol=String(query.symbol || "").trim().toUpperCase();
  if(!query.symbol) {
    message("请输入要查询的标的代码。",true);
    return;
  }
  $("marketResult").replaceChildren();
  run(async()=>{
    const response=await request("market-availability",query);
    const reasons={unsupported:"不支持该用途",unconfigured:"未配置凭据",not_entitled:"凭据已保存但未启用该采集产品或未获授权",outside_scope:"未纳入当前采集范围或历史起点之外",
      unpublished:"尚未发布",version:"当前版本未接入",scope_changed:"原名录超出许可范围",offline:"采集服务未启动或离线",
      confirmed_live:"已核实当前会话实时回执",delayed:"仅有延迟行情",pending:"等待当前合约实时回执",
      archived:"本机已有该日开发区归档回读凭证，但尚未与远端主盘核验全区间覆盖",
      published:"本机已有开发区发布记录，但尚未与远端主盘核验全区间覆盖",no_ledger:"本机尚未建立该源账本",missing:"本机账本确认区间存在缺失或不完整",observed:"本机账本已有收数证据，尚未与 Drive 主盘核验全区间覆盖",
      observed_only:"本机仅有历史收数证据，实时新鲜度与远端覆盖均未确认",no_trade:"本机账本已确认无成交（远端全区间尚未核验）",settled_sparse:"本机已复核部分分钟无成交（远端全区间尚未核验）",quiet_days:"部分日期确认无成交，未证明全区间齐备",unknown:"暂时无法核对"};
    const gapMeta={
      no_local_record:{label:"本机无记录",tone:"info",rowClass:"isNoLocalRecord",summary:"本机账本无该区间收数记录（未采集或未收数不代表无缺口）。"},
      remote_unverified:{label:"远端尚未核验",tone:"warn",rowClass:"isRemoteUnverified",summary:"本机账本已有收数证据；只读查询不连远端 Drive，尚未核验主盘全区间覆盖，不代表无缺口。"},
      confirmed_gap:{label:"确认缺口",tone:"bad",rowClass:"isConfirmedGap",summary:"已启用采集且本机账本确认该区间存在数据缺失或不完整。"}
    };
    $("marketResult").replaceChildren(...(response.availability || []).map(item=>{
      const gapCode=classifyGapStateClient(item);
      const meta=gapMeta[gapCode] || gapMeta.no_local_record;
      const row=document.createElement("div");
      row.className="gapResultRow "+meta.rowClass;
      row.dataset.gapState=gapCode;
      row.dataset.reason=item.reason || "";
      const head=document.createElement("div");
      head.className="gapResultHead";
      const title=document.createElement("span");
      title.className="gapResultTitle";
      title.textContent=query.symbol+" · "+item.kind+" · "+item.source;
      const badge=makeStateSpan(item.gap_label || meta.label,meta.tone);
      badge.dataset.gapBadge=gapCode;
      head.append(title,badge);
      const detail=document.createElement("p");
      detail.className="gapResultDetail";
      const parts=[reasons[item.reason] || sanitizeDisplayReason(item.reason, "暂时无法核对")];
      if(item.latest) parts.push("最近数据日 "+formatTimestampWithZone(item.latest));
      if(item.reason==="unconfigured" && item.credential) parts.push("缺少："+item.credential+"（请到「连接与凭据」配置）");
      else if(item.reason==="not_entitled") parts.push("下一步：凭据已保存，请到下方对应资产采集设置开启产品（无需重配凭据）");
      parts.push(meta.summary);
      detail.textContent=parts.join(" · ");
      row.append(head,detail);
      return row;
    }));
  });
};
// Older loopback-only installations may still need to detach an existing plan.
if(viaWeb) {
  $("legacyBroker").remove();
  $("retiredControls").remove();
} else submit("broker",async data=>{
  if(!state?.summary || !state.ibkr || state.marketChannel) throw new Error("changed");
  if(data.get("mode")==="live" && !confirm("将保存 Live 账户凭据。行情网关保持只读，不会发出委托。"))return;
  await request("ibkr",{value:Object.fromEntries(data)});
  return state.production?"IBKR 凭据已保存，请在采集与存储中确认许可":"IBKR 凭据已保存，网关仍需单独登录";
});
submit("thetaForm",async data=>{
  await request("theta",{value:data.get("key")});
  return state.production
    ? "凭据已保存。请到「采集与存储」开启对应采集并核对运行与收数状态。"
    : "凭据已保存，请按需重启期权采集服务。";
});
click("reload",async()=>{await request("list");return "快照清单已更新";});
submit("backup",async data=>{
  if(data.get("password")!==data.get("repeat")) throw new Error("password");
  await request("backup",{password:data.get("password")});
  await request("list");
  return "加密快照已上传并回读校验";
});
submit("restore",async data=>{
  const args=Object.fromEntries(data);
  const {preview}=await request("preview",args);
  const items=[preview.mode && "IBKR "+preview.mode.toUpperCase(),preview.theta && "ThetaData API Key",preview.databento && "Databento API Key",preview.smtp && "SMTP 草稿（需重新测试）",preview.production && "采集设置和历史归档密钥"].filter(Boolean);
  if(!confirm("即将从 "+args.name+" 覆盖本机的 "+items.join("、")+"。请确认已备份本机旧值。不会恢复委托授权。")) return;
  await request("restore",{...args,ticket:preview.ticket});
  return "已恢复选定凭据，策略和委托保持关闭";
});
click("strategySource",async()=>{
  if(!state.localFeed || !confirm("已核对券商记录、未结委托与持仓，确认停用策略专用 IB 行情？本机账本会保留。")) return;
  await request("strategy-source",{enabled:false});
  return "策略行情已停用，本机账本保留";
});
click("gatewayLogin",async()=>{
  const retry=["needs_attention","waiting_for_2fa"].includes(state.gateway);
  if(!confirm((retry?"仅在上次登录已经结束、账户持有人已准备好时重试。":"")+
    "使用已保存的 "+state.mode.toUpperCase()+" 登录只读行情网关？请在手机上核对。此操作不授权委托。"))return;
  await request(retry?"retry-gateway":"login-gateway",{mode:state.mode});
  return "已请求登录，请留意手机验证和网关状态";
});
click("gatewayStop",async()=>{await request("stop-gateway");return "已停止本页启动的只读网关";});
submit("libraryForm",async data=>{
  await request("library",{profile:await file(data,"profile")});return "已保存独立策略库连接";
});
click("pull",async()=>{await request("pull");return "拉取和回读校验完成";});
click("sdk",async()=>{await request("sdk");return "已安装并校验执行 SDK";});
click("stop",async()=>{await request("stop");return "旧策略进程已停止，请核对未结委托及持仓";});
for(const id of ["stopOrders","quickStop"]) click(id,async()=>{
  await request("stop-orders");return "已停止新增委托，不会自动撤单或平仓，请单独核对未结委托及持仓";
});
submit("orderForm",async data=>{
  const mode=state.legacyMode ?? state.mode;
  if(!confirm("确认更新旧 "+channelNames[mode]+" 账户的本地未决记录？请先在券商端核对账户、委托和持仓。"))return;
  await request("reconcile",{mode,account:data.get("account"),confirm:"RECONCILE"});
  return "对账完成，未提交新委托";
});
setInterval(()=>{if(document.visibilityState==="visible") refresh(true);},6000);

const channelNames={paper:"Paper",live:"Live"};
const onboardingStates={
  unconfigured:"未配置",saved:"凭据已保存",installing:"正在安装接入组件",
  connecting:"正在连接只读网关",waiting_for_2fa:"等待手机验证",verifying:"正在核验账户与本金",
  ready:"已建账",reconciliation_required:"已建账，资金待核验",retry:"未完成，请重试",
  replay:"回放演练",disabled:"账户服务未启用"
};
function channelMarketReason(s, ch) {
  if (!("marketChannel" in s)) return "当前版本不支持独立参考行情通道";
  const c = s.channels?.[ch];
  if (!c) return "未配置凭据";
  if (c.simulated) return "回放演练模式，不连接券商只读行情";
  if (c.onboarding?.state === "disabled") return "账户服务未启用";
  if (!c.configured) return "未配置凭据，请先在上方保存该通道凭据";
  return "";
}
function formatMarketChoiceStatus(s, ch) {
  const c = s.channels?.[ch];
  const gw = s.channelGateways?.[ch];
  const gwLabels = {
    external: "外部管理", stopped: "只读网关已停止", ready: "只读网关已就绪",
    startup: "只读网关登录中", waiting_for_2fa: "等待手机验证",
    needs_attention: "只读网关需检查", backoff: "只读网关等待重试"
  };
  const configText = c?.configured ? "已配置凭据" : "未配置凭据";
  const gwText = c?.simulated ? "回放演练" : (gwLabels[gw] || "状态待核实");
  const reason = channelMarketReason(s, ch);
  const parts = [configText, gwText];
  if (c?.onboarding?.alias) parts.push("已建账 " + c.onboarding.alias);
  if (s.marketChannel === ch) parts.push("当前生效");
  if (reason && c?.configured) parts.push("不可选：" + reason);
  return parts.join(" · ");
}
function marketChannelRadios(form) {
  return form ? Array.from(form.elements).filter(el => el.type === "radio" && el.name === "marketChannel") : [];
}
function selectedMarketRadio(form) {
  return marketChannelRadios(form).find(el => el.checked)?.value || "";
}
function renderMarketChannel(s) {
  const form = $("marketChannelForm");
  const active = s.marketChannel || "";
  const activeLabel = channelNames[active];
  const source = activeLabel
    ? "行情通道 · " + activeLabel + "（只读）"
    : s.ibkr
      ? "当前沿用旧版独立行情配置。切换为 Paper 或 Live 只读通道后，将停用旧行情网关。"
      : "行情通道 · 未启用";
  text("marketSource", source);
  text("marketChannel", source);
  if ($("openChannels")) {
    text("openChannels", activeLabel ? "更换通道" : "接入 IBKR Paper / Live");
  }
  const supported = "marketChannel" in s;
  $("marketChannelRow").hidden = !supported;
  if (!supported) {
    text("marketChannelPending", "");
    text("marketChannelReason", "");
    $("setMarketChannel").hidden = true;
    return;
  }
  $("setMarketChannel").hidden = false;
  const radios = Object.fromEntries(marketChannelRadios(form).map(el => [el.value, el]));
  const reasons = [];
  const selectable = [];
  for (const ch of ["paper", "live"]) {
    const reason = channelMarketReason(s, ch);
    if (radios[ch]) radios[ch].disabled = !!reason;
    text(ch === "paper" ? "marketPaperStatus" : "marketLiveStatus", formatMarketChoiceStatus(s, ch));
    if (reason) reasons.push(channelNames[ch] + " 不可选：" + reason);
    else selectable.push(ch);
  }
  const defaultChoice = selectable.includes(active) ? active : (selectable[0] || "");
  if (!isFormDirty(form)) {
    marketChannelBaseline = defaultChoice;
    for (const ch of ["paper", "live"]) {
      if (radios[ch]) radios[ch].checked = ch === defaultChoice;
    }
  }
  const picked = selectedMarketRadio(form);
  const pickedReason = picked ? channelMarketReason(s, picked) : "";
  if (!selectable.length) {
    text("marketChannelPending", "待保存选择：无可选通道");
  } else if (!picked || picked === active) {
    text("marketChannelPending", activeLabel ? "" : "请选择一个已配置的只读通道");
  } else {
    const fromText = activeLabel || (s.ibkr ? "旧版独立行情" : "未启用");
    text("marketChannelPending", "待保存选择：" + channelNames[picked] + "（尚未生效，确认后将从「" + fromText + "」切换为「" + channelNames[picked] + "」）");
  }
  text("marketChannelReason", reasons.join("；"));
  const btn = $("setMarketChannel");
  btn.disabled = !picked || !!pickedReason || picked === active;
  text("setMarketChannel",
    !selectable.length ? "暂无可选行情通道"
    : picked === active ? "更换通道（当前：" + activeLabel + "）"
    : "更换通道 · 切至 " + channelNames[picked]);
}
function renderOnboarding(s,selected) {
  const cfg=s.channels[selected], gateway=s.channelGateways[selected], name=channelNames[selected];
  const stage=cfg.onboarding?.state;
  for(const [key,label] of Object.entries(channelNames)) {
    const c=s.channels[key], progress=c.onboarding;
    const detail=onboardingStates[progress?.state] || (c.configured?"已保存":"未配置");
    const ready=progress?.state==="ready";
    const id=key+"Progress";
    text(id,label+" · "+detail+(progress?.alias?" · "+progress.alias:""));
    $(id).classList.toggle("ready",ready);
  }
  $("openAccounts").hidden=!viaWeb || !Object.values(s.channels).some(c=>c.onboarding?.alias || c.entities?.length);
  renderMarketChannel(s);
  const account=$("channelProfile").elements.namedItem("account");
  account.placeholder=selected==="live"?"Live 用 U 加数字":"Paper 用 DU 加英文字母或数字";
  account.pattern=selected==="live"?"U[0-9]+":"DU[A-Za-z0-9]+";
  account.title=account.placeholder;
  const stopped=["external","stopped"].includes(gateway);
  const retry=["needs_attention","waiting_for_2fa"].includes(gateway);
  const pending=["installing","connecting","verifying"].includes(stage);
  text("channelSave",(cfg.configured?"更新":"保存")+" "+name+(cfg.simulated || !stage || stage==="disabled"?" 凭据":" 并只读接入"));
  $("channelSave").disabled=!stopped || cfg.armed || pending;
  const installRetry=gateway==="external" && stage==="retry";
  $("channelLogin").hidden=cfg.simulated || stage==="disabled" || !cfg.configured || pending || !(gateway==="stopped" || retry || installRetry);
  text("channelLogin",installRetry?"重试安装并登录":retry?"确认后重新登录":"登录只读网关");
  $("channelRetry").hidden=cfg.simulated || !cfg.configured || gateway!=="ready" ||
    !["ready","retry","reconciliation_required"].includes(stage);
  $("channelRetry").disabled=cfg.armed;
  text("channelRetry",stage==="ready"?"重新核验账户":stage==="reconciliation_required"?"重新核验资金":"重新核验并建账");
  $("channelLogout").hidden=stopped;
  text("channelHelp",({
    waiting_for_2fa:"请在手机上确认 IBKR 登录。仅在上一次登录已结束后再重试。",
    reconciliation_required:"账户已建账，资金仍待核验。请核对原账本、持仓和未结委托。重试后以实际核验结果为准，资金核验通过前不可分配。",
    retry:gateway==="ready"?"请检查账户与券商回报后重试核验，无需重填密码。":"请核对网关状态和登录信息后重试。",
    disabled:errors.accounts_disabled
  })[stage] || (pending?"进度会自动刷新，无需重复提交。":
    !stopped?"更换凭据前先停用此通道并停止网关，核对未结委托与持仓。":"已保存的用户名、账号和密码不会回显。"));
}
const BLOCK_REASON_LABELS={
  authorization_disabled:"未开启交易授权",
  legacy_temporary_authorization_not_migrated:"检测到旧版临时许可，未自动升级为持久授权，请重新核验后显式开启",
  authorization_store_unreadable:"交易授权状态无法读取或权限异常，已阻断恢复",
  credentials_missing:"未配置该通道凭据或允许账号",
  account_identity_changed:"通道绑定的券商账号已变更，与已授权账户主体不符（严禁跨账户转移许可）",
  credentials_changed:"通道凭据已变更，请重新检查并确认交易授权",
  gateway_not_ready:"只读行情网关未就绪",
  stop_new_orders_active:"全局或实体停单围栏生效中",
  ledger_unreadable:"账本无法读取或结果不明，已保守阻断新增委托",
  entity_binding_missing:"实体账户绑定缺失或与配置账号不匹配",
  reconciliation_required:"实体对账未清洁或资金待核验",
  reconciliation_or_quarantine_block:"存在对账未清洁或外部持仓隔离，已阻断新增委托",
  entity_reconciliation_conflict:"实体对账存在冲突，请先核对持仓与未结委托",
  initial_funding_unverified:"初始资金尚未核验，暂不可分配或交易",
  reconcile_open_orders_required:"存在待核对的未结委托，请先完成对账",
  external_positions_quarantined:"存在外部持仓隔离，需先核对持仓",
  read_only_gateway_unverified:"只读网关状态未核验",
  preflight_required:"Live 实盘预检未通过",
  missing_parent_risk_profile:"尚未设置账户风控",
  risk_profile_missing:"尚未设置账户风控或风控档案已变更",
  parent_child_dominance_violation:"子账户风控额度超出主账户风控上限，请先调整风控",
  strategy_binding_missing:"策略绑定缺失、未达稳态或绑定修订已变更",
  pending_orders_detected:"存在未决订单或未释放资金预留，已阻断恢复以防重复送单",
  routes_or_quote_invalid:"交易合约对照表、本机报价许可或执行依赖未就绪或已变更",
  worker_start_failed:"执行服务启动或握手失败",
  worker_exited:"执行服务异常退出，请核对委托与持仓后再恢复"
};
const EXEC_STATE_LABELS={
  executing:"执行中",
  blocked:"已阻断（禁止新增委托）",
  watching:"仅观察（未授权执行）",
  stopped:"已停止"
};
function formatAuthState(c) {
  const enabled=c.authorizationEnabled===true;
  if(enabled) {
    const alias=c.authorizationAccountId ? " · 实体 "+c.authorizationAccountId : "";
    return "已开启（持久，无固定到期）"+alias;
  }
  if(c.legacyTemporaryDetected) {
    return "未开启（检测到旧版临时许可，未自动升级）";
  }
  return "未开启";
}
function deriveExecState(c) {
  if(typeof c.executionState==="string" && c.executionState) return c.executionState;
  if(c.executing || c.armed) return "executing";
  if(c.authorizationEnabled) return "blocked";
  if(c.worker?.mode==="watch") return "watching";
  return "stopped";
}
function formatBlockReasons(c) {
  const list=Array.isArray(c.blockReasons) ? c.blockReasons : (c.armed ? [] : ["authorization_disabled"]);
  if(!list.length) return "无阻断";
  return list.map(code=>BLOCK_REASON_LABELS[code] || errors[code] || sanitizeDisplayReason(code, "当前存在阻断条件，请核对账户与风控状态")).join("；");
}
function renderTriplet(prefix,c) {
  const authEl=$(prefix+"AuthState"), execEl=$(prefix+"ExecState"), blockEl=$(prefix+"BlockReasons");
  if(!authEl || !execEl || !blockEl) return;
  const execState=deriveExecState(c);
  authEl.textContent=formatAuthState(c);
  authEl.classList.toggle("stateExecuting",c.authorizationEnabled===true);
  authEl.classList.toggle("stateBlocked",!!c.legacyTemporaryDetected && !c.authorizationEnabled);
  execEl.textContent=EXEC_STATE_LABELS[execState] || "待核实";
  execEl.classList.toggle("stateExecuting",execState==="executing");
  execEl.classList.toggle("stateBlocked",execState==="blocked");
  const reasonsText=formatBlockReasons(c);
  blockEl.textContent=reasonsText;
  blockEl.classList.toggle("stateBlocked",execState==="blocked" || !!c.legacyTemporaryDetected);
}
function renderChannels(s) {
  const selected=$("channel").value;
  const cfg=s.channels[selected], gateway=s.channelGateways[selected];
  renderOnboarding(s,selected);
  const modes={off:"未配置账户执行",stopped:"执行未启动",watch:"仅监听",execute:"账户执行已启动"};
  const states={external:"未托管",stopped:"已停止",ready:"已就绪",startup:"登录中",
    waiting_for_2fa:"等待手机验证",needs_attention:"需检查",backoff:"等待重试"};
  for(const name of ["paper","live"]) {
    const c=s.channels[name];
    const authBrief=c.authorizationEnabled?"持久交易授权已开启":(c.armed?"本机已许可":"未开启交易授权");
    text(name+"Channel",authBrief+
      "。只读网关："+(states[s.channelGateways[name]] || "待核实")+
      "，子账户 "+c.subAccountCount+"，生效停单 "+c.activeFences+"，隔离标的 "+c.quarantinedSymbols+"。"+
      (modes[c.worker?.mode] || "")+(c.worker?.reason ? "。"+formatUserError(c.worker.reason) : ""));
    renderTriplet(name,c);
  }
  renderTriplet("selected",cfg);
  text("channelNotice",cfg.simulated?"回放环境仅演练持久交易授权与停单，不连接券商，不授权真实交易。":
    cfg.onboarding && cfg.onboarding.state!=="disabled"?
    "保存后自动连接只读网关。按提示完成手机验证，账户核验通过后自动建账。资金核验通过后方可分配，不会开启交易授权。":
    "保存凭据不会开启交易授权。请核对账户服务和只读网关状态。");
  text("channelTitle",selected.toUpperCase()+" · "+(cfg.simulated?"回放演练":"持久交易授权"));
  const target=$("channelTarget"), entities=cfg.entities || [];
  const current=cfg.targetAccountId || cfg.authorizationAccountId || target.value;
  const optionKey=entities.map(e=>e.id).join("\0");
  if(target.dataset.options!==optionKey) {
    target.dataset.options=optionKey;
    target.replaceChildren(new Option("仅检查通道，不授予账户执行许可",""),...entities.map(e=>new Option(e.id,e.id)));
  }
  const nextTarget=entities.some(e=>e.id===current)?current:"";
  if(target.value!==nextTarget) target.value=nextTarget;
  target.disabled=!!(cfg.executing || cfg.armed);
  const chosen=entities.find(e=>e.id===target.value);
  const childModeLabels={watch:"仅观察",execute:"执行中",off:"已关闭",stopped:"已停止"};
  text("channelBindings",chosen ? [
    chosen.id+" · 实体执行开关"+(chosen.enabled?"已开":"已关"),
    ...chosen.children.map(c=>c.id+" · "+(c.plan || "未分配")+" "+(c.version || "")+
      (c.digest?" · 摘要 "+c.digest+" · 绑定修订 "+c.bindingRevision:"")+" · 资金 "+(c.capital ?? "待核实")+" · 风控 "+(c.risk || "未设置")+" · "+(childModeLabels[c.mode] || "待核实")+
      " · 子账户开关"+(c.enabled?"已开":"已关")),
    (cfg.targetAccountId===chosen.id || (cfg.authorizationEnabled && cfg.authorizationAccountId===chosen.id))?
      "已绑定该实体；请在账户管理核对执行回执。":"尚无对应交易授权。"
  ].join("；"):"选择实体并确认对应的券商账号。开启交易授权不会自动修改实体或子账户开关。");
  if ($("tradableTargetsView")) {
    const tt = chosen?.tradableTargets || cfg.tradableTargets;
    if (!tt || (!tt.trade_targets?.length && !tt.reference_inputs?.length)) {
      text("tradableTargetsView", "暂无绑定策略派生的交易标的（新增行情标的不扩大交易范围）。");
    } else {
      const tLines = [];
      tLines.push("可交易目标（由绑定策略自动确定）：" + (tt.trade_targets?.length
        ? tt.trade_targets.map(t => {
          const srcs = (t.strategies || []).map(p => p.strategy_id + (p.strategy_version ? "@" + p.strategy_version : "")).join(",");
          const st = t.order_allowed ? ("conId " + t.con_id + " · 可委托") : ("已阻断新增委托：" + (t.block_reason === "contract_ambiguous" ? "合约多候选无法唯一确认" : "合约未确认"));
          return t.symbol + " [" + srcs + "] · " + st;
        }).join("；")
        : "无"));
      tLines.push("仅供参考行情输入（不进入交易范围）：" + (tt.reference_inputs?.length
        ? tt.reference_inputs.map(r => r.symbol + " [" + (r.strategies || []).map(p => p.strategy_id).join(",") + "]").join("；")
        : "无"));
      text("tradableTargetsView", tLines.join("\n"));
    }
  }
  const worker=cfg.worker, route=worker?.route;
  const managed=worker && worker.mode!=="off";
  text("permissionHelp",managed?
    "交易授权不会更改实体及子账户的执行开关。两层开关均打开且通过恢复前核验后，执行服务可提交通过审批和风控的新委托，旧信号不会补发。":
    "当前只管理通道持久交易授权与停单。未配置账户执行时，授权不会自动开启账户执行。");
  $("routeRow").hidden=!managed;
  text("routeInfo",route?route.accountId+" · "+Object.entries(route.contracts).map(([symbol,id])=>symbol+" → "+id).join("，"):"尚未保存合约。");
  $("routeSave").disabled=!chosen || cfg.armed || worker?.mode==="stopped";
  $("routeRemove").disabled=!route;
  $("routeSdk").disabled=s.sdk || s.signals;
  text("routeSdk",s.sdk?"执行 SDK 已安装":"安装锁定版执行 SDK");
  $("channelProbe").disabled=!cfg.configured || cfg.armed || (!cfg.simulated && gateway!=="ready");
  const sameEnabledTarget=cfg.authorizationEnabled===true && (cfg.authorizationAccountId ?? "")===target.value;
  $("channelArm").disabled=!cfg.configured || (!sameEnabledTarget && (
    !cfg.probed || (cfg.probeTargetAccountId ?? "")!==target.value ||
    (managed && (!chosen || route?.accountId!==chosen.id || !s.sdk))
  ));
  $("channelStop").disabled=!cfg.configured && !cfg.authorizationEnabled && !cfg.armed;
}
$("channelTarget").onchange=()=>{
  clearFormState($("routeForm"));
  renderChannels(state);
};
$("channel").onchange=()=>{
  clearFormState($("routeForm"));
  clearFormState($("channelProfile"));
  clearFormState($("channelGrant"));
  renderChannels(state);
};
$("marketChannelForm").onchange=()=>{
  syncFormDirty($("marketChannelForm"));
  if(state) renderMarketChannel(state);
};
click("routeSdk",async()=>{
  await request("sdk");
  return "已安装执行 SDK，未开启交易授权";
});
async function changeRoutes(channel,routes) {
  const args={channel,routes};
  if(!viaWeb) args.key=await confirmSensitive();
  await request("ibkr-channel",args);
}
submit("routeForm",async data=>{
  const channel=$("channel").value, account_id=$("channelTarget").value;
  if(!account_id || !data.has("approved")) throw new Error("route");
  await changeRoutes(channel,{operation:"save",account_id,non_display_execution:true,
    contracts:await file(data,"contracts",65536)});
  return "合约已保存。请核对列表并重新执行只读检查。";
});
click("routeRemove",async()=>{
  const channel=$("channel").value;
  if(!confirm("确认撤销 "+channel.toUpperCase()+" 的合约并暂停对应执行？请另行核对挂单与持仓。")) return;
  await changeRoutes(channel,{operation:"remove"});
  return "合约已撤销并已暂停对应执行";
});
submit("channelProfile",async data=>{
  const channel=$("channel").value;
  if(channel==="live" && !confirm("确认保存 Live 账户凭据？只读接入不会开启交易授权。")) return;
  await request("ibkr-channel",{channel,value:{...Object.fromEntries(data),mode:channel}});
  return channel.toUpperCase()+" 通道已保存，交易授权保持关闭";
});
$("marketChannelForm").onsubmit=event=>{
  event.preventDefault();
  const form=$("marketChannelForm");
  if(guardConflict(form)) return;
  if(!state) return;
  const targetChannel=selectedMarketRadio(form);
  if(!["paper","live"].includes(targetChannel)) {
    message("请先选择可用的参考行情通道。",true);
    return;
  }
  const reason=channelMarketReason(state,targetChannel);
  if(reason) {
    message(channelNames[targetChannel]+" 不可选："+reason,true);
    return;
  }
  if(targetChannel===state.marketChannel) {
    message(channelNames[targetChannel]+" 已是当前生效的参考行情来源。");
    return;
  }
  const fromLabel=channelNames[state.marketChannel] || (state.ibkr?"旧版独立行情":"未启用");
  const toLabel=channelNames[targetChannel];
  if(!confirm("确认将 IBKR 参考行情来源从「"+fromLabel+"」切换为「"+toLabel+"」（仅只读连接）？不会改变上方当前操作通道、账户绑定、委托许可、风控或采集开关。")) {
    message("已取消切换，当前生效来源仍为 "+fromLabel+"。");
    return;
  }
  run(async()=>{
    activeSubmittingForm=form;
    let reply;
    try {
      reply=await request("ibkr-channel",{channel:targetChannel,market:true});
    } finally {
      activeSubmittingForm=null;
    }
    if(reply?.status?.marketChannel!==targetChannel) {
      throw new Error("changed");
    }
    dirtyForms.delete(form);
    conflictedForms.delete(form);
    renderConflictBanner();
    renderMarketChannel(reply.status);
    return "IBKR 参考行情来源已从「"+fromLabel+"」切换为「"+channelNames[reply.status.marketChannel]+"」（仅只读），请在「采集与存储」核对连接与实际收数。";
  });
};
click("channelRetry",async()=>{
  const channel=$("channel").value;
  await request("probe-channel",{channel,target:""});
  return "已请求重新核验，请查看 "+channelNames[channel]+" 接入进度。";
});
click("channelLogin",async()=>{
  const channel=$("channel").value;
  const retry=["needs_attention","waiting_for_2fa"].includes(state.channelGateways[channel]);
  if(!confirm("确认使用 "+channelNames[channel]+" 账户登录只读网关？请在手机上核对。")) return;
  await request("login-channel-gateway",{channel,retry});
  return "已请求登录，请核对手机验证";
});
click("channelLogout",async()=>{
  await request("stop-channel-gateway",{channel:$("channel").value});
  return "所选网关已停止，已暂停该通道执行（持久授权选择已保留，重连就绪后须通过全量核验方可恢复）";
});
click("channelProbe",async()=>{
  const channel=$("channel").value;
  await request("probe-channel",{channel,target:$("channelTarget").value});
  return state.channels[channel].simulated?"已核对演练配置，未连接券商":"只读检查已通过";
});
submit("channelGrant",async data=>{
  const channel=$("channel").value;
  const target=data.get("target") || $("channelTarget").value || "";
  const aliasLabel=target || "当前通道（未指定实体）";
  const impact=channel==="live" && !state.channels[channel].simulated
    ? "将持久开启 Live 实盘交易授权（无固定到期时间，直到手动关闭）。重启或网关重连后恢复执行前仍须重新核验账户、未决订单、资金、策略绑定与风控；已开启实体和子账户开关时可提交真实委托。"
    : "将持久开启 "+channelNames[channel]+" 交易授权（无固定到期时间，直到手动关闭）。不会自动更改实体或子账户执行开关。";
  if(!confirm("确认开启 "+channelNames[channel]+"（绑定实体："+aliasLabel+"）的持久交易授权？"+impact)) return;
  const reply=await request("enable-channel-authorization",{channel,...Object.fromEntries(data)});
  const auth=reply?.channelAuthorization;
  const chState=reply?.status?.channels?.[channel] || state.channels[channel];
  if(chState && deriveExecState(chState)==="blocked") {
    return "已保留持久交易授权开关，但当前执行已阻断："+formatBlockReasons(chState)+"。请处理后再复核。";
  }
  if(auth?.idempotent) {
    return channelNames[channel]+" 持久交易授权已处于开启状态（幂等确认，无固定到期时间）。";
  }
  return chState?.worker?.mode==="execute"
    ? "已持久开启 "+channelNames[channel]+" 交易授权，执行进程已启动，原有开关保持不变。请核对账户回执及券商记录。"
    : "已持久开启 "+channelNames[channel]+" 交易授权（无固定到期时间，不会自动开启实体/子账户开关）。";
});
click("channelStop",async()=>{
  const channel=$("channel").value;
  const chState=state.channels[channel];
  const aliasLabel=chState?.authorizationAccountId || chState?.targetAccountId || $("channelTarget").value || "当前通道";
  if(!confirm("确认关闭 "+channelNames[channel]+"（绑定实体："+aliasLabel+"）的交易授权？关闭交易授权会立即阻止新增委托，不会自动撤单或平仓，请单独核对已有挂单与持仓。")) return;
  await request("disable-channel-authorization",{channel});
  return "已关闭 "+channelNames[channel]+" 交易授权并立即阻止新增委托；不会自动撤单或平仓，请单独核对已有挂单与持仓。";
});
function updateFenceFields() {
  const scope=$("scope").value;
  for(const [id,hidden] of [["entityTarget",scope==="global"],["subTarget",scope!=="sub_account"]]) {
    $(id).hidden=hidden;
    $(id).querySelector("input").disabled=hidden;
  }
}
$("scope").onchange=updateFenceFields;
$("stopFence").onsubmit=e=>{
  e.preventDefault();
  const form=$("stopFence");
  if(guardConflict(form)) return;
  run(async()=>{
    text("fenceReport","");
    const args=Object.fromEntries(new FormData(form));
    if(!confirm("确认立即触发紧急停单？关闭交易授权或紧急停单会立即阻止新增委托，不会自动撤单或平仓，请单独核对已有挂单与持仓。")) return;
    activeSubmittingForm=form;
    let fence;
    try {
      ({fence}=await request("stop-new-orders",args));
    } finally {
      activeSubmittingForm=null;
    }
    clearFormState(form);
    text("fenceReport","本次停单范围内，未结委托 "+fence.openOrders+" 笔，剩余持仓 "+fence.openPositions+" 项。不会自动撤单或平仓，请单独核对已有挂单与持仓。");
    return "停单已生效并立即阻止新增委托；不会自动撤单或平仓，请单独核对已有挂单与持仓。";
  });
};

if (viaWeb) {
  $("login").hidden=true;
  $("backToWeb").hidden=false;
  $("removeRow").hidden=false;
  submit("removeCredential",async data=>{
    await request("remove-credential",{source:data.get("source")});
    return "已移除所选凭据";
  });
  window.addEventListener("pageshow",event=>{if(event.persisted) location.reload();});
  window.addEventListener("pagehide",()=>{
    clearConsole();
  });
  run(async()=>{
    try { if(sessionStorage.getItem(interrupted)) { lock(); return; } } catch { /* optional */ }
    const reply=await fetch("/api/v1/me/capabilities",{cache:"no-store",credentials:"same-origin",redirect:"error"});
    const identity=await reply.json();
    if(closingAttempt) return;
    if(!reply.ok || identity.subject!=="admin" || !identity.csrf_token){lock();return;}
    session=identity.csrf_token;
    const initialTtl=parseExpiresIn(reply.headers?.get?.("X-Admin-Session-Expires-In"),identity.expires_in);
    scheduleExpiry(initialTtl ?? DEFAULT_SESSION_TTL_SECONDS);
    lastRenewAt=Date.now();
    await request("status",{},session,undefined,{background:true});
    if(state?.drive && !state?.signals) await request("list",{},session,undefined,{background:true});
  });
}
