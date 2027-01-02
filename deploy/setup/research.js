"use strict";
(() => {
  const legacy = $("researchSettings")?.closest(".row")?.querySelector("h2");
  if (legacy) legacy.textContent = "旧版研究任务（仅兼容）";
  const descriptions = {
    unconfigured: "请先完成研究调度配置",
    drive_missing: "请连接研究目录",
    directory_missing: "请连接研究目录",
    drive_unconfigured: "请连接研究目录",
    colab_missing: "请核对 Colab 账号",
    colab_identity: "请核对 Colab 账号",
    colab_account_missing: "请核对 Colab 账号",
    paused: "已暂停派单",
    awaiting_restart: "配置已保存，等待服务应用",
    missing_or_stale: "未收到调度状态，请核对 Colab 账号与服务状态",
    health_or_budget: "请核对主机状态、剩余 CU 预算与资源回收记录",
    program_required: "当前计划尚未绑定获准计算程序，暂不能执行",
    grant_required: "缺少有效的独立计算许可",
    license_required: "请核对输入数据与云端计算授权",
    verification_failed: "核验未通过，请核对计划、计算证明与回收结果",
    reconcile: "请核对在途任务、结果读回与计量",
    meter_pending: "已有释放凭据，仍需核实独立计量",
    release_unknown: "远端资源释放或计量尚未核实",
    unreadable: "配置或账本无法读取"
  };
  const scopeLabels = {
    "drive.readonly": "研究目录只读权限",
    "https://www.googleapis.com/auth/drive.readonly": "研究目录只读权限",
    "drive.file": "结果目录受限写入权限",
    "https://www.googleapis.com/auth/drive.file": "结果目录受限写入权限",
    "research-dev": "开发快照只读权限",
    "research-in": "计划收件只读权限",
    "research-out": "结果目录受限写入权限"
  };
  function formatMissingScope(raw) {
    const key = String(raw || "").trim();
    if (!key) return "";
    if (scopeLabels[key]) return scopeLabels[key];
    const lower = key.toLowerCase();
    if (lower.includes("readonly")) return "研究目录只读权限";
    if (lower.includes("drive.file") || lower.includes("write") || lower.includes("out")) return "结果目录受限写入权限";
    if (lower.includes("dev")) return "开发快照只读权限";
    if (lower.includes("in")) return "计划收件只读权限";
    return "研究目录受限权限";
  }
  Object.assign(errors, {
    research_preflight: "预检未通过，请核对研究目录、Colab 账号与策略额度。",
    research_budget: "预算上限须大于低余额阈值（最多 6 位小数），并发上限须在 1 至 8 之间。",
    reconcile_research: "请先停派，核对在途任务、结果回读、资源释放与独立计量。",
    research_service: "研究调度服务未能启动，已保持停派。请联系运维检查服务状态。",
    colab_identity: "请核对 Colab 账号，填写已获授权的专用邮箱。"
  });
  globalThis.renderResearch = value => {
    $("v4Tab").hidden = !value;
    if (!value) {
      text("v4State", "");
      text("v4Reason", "");
      if ($("v4DriveMapping")) text("v4DriveMapping", "");
      if ($("v4MissingScopes")) {
        $("v4MissingScopes").hidden = true;
        text("v4MissingScopes", "");
      }
      $("v4").hidden = true;
      return;
    }
    const stages = [value.saved ? "已保存" : "未保存", value.enabled ? "请求启用" : "未启用",
      value.effective ? "已应用" : "待确认", value.accepting ? "接收计划" : "未接单"];
    text("v4State", stages.join(" · ") + "。活动会话 " + (value.active ?? "待核实")
      + "，待结算 " + (value.unsettled ?? "待核实")
      + "。本轮核验通过 " + (value.verified ?? "待核实") + "，阻断 " + (value.blocked ?? "待核实")
      + "。最近对账 " + (value.at ?? "待核实"));
    const rawReasons = Array.isArray(value.reasons) ? value.reasons : [];
    const reasonItems = [];
    const addReason = msg => {
      if (msg && !reasonItems.includes(msg)) reasonItems.push(msg);
    };
    const missingDirectory = !value.driveMapping && !value.restrictedDriveReady;
    const missingColab = !!(value.colabAccountMissing || value.missingColabAccount ||
      rawReasons.some(k => ["colab_missing", "colab_identity", "colab_account_missing"].includes(k)));
    for (const key of rawReasons) {
      if (key === "unconfigured") {
        if (missingDirectory) addReason("请连接研究目录");
        else if (missingColab || (!value.email && !value.saved)) addReason("请核对 Colab 账号");
        else addReason(descriptions.unconfigured);
      } else if (descriptions[key]) {
        addReason(descriptions[key]);
      } else {
        addReason("当前暂不可派单，请核对研究目录、Colab 账号与预算配置");
      }
    }
    if (!reasonItems.length && !value.saved) {
      if (missingDirectory) addReason("请连接研究目录");
      else if (missingColab || !value.email) addReason("请核对 Colab 账号");
    }
    text("v4Reason", reasonItems.join("。"));
    const mappingEl = $("v4DriveMapping");
    if (mappingEl) {
      if (value.driveMapping) {
        mappingEl.textContent = "已连接研究目录（开发快照只读 · 计划收件只读 · 结果目录受限写 · 留出集独立隔离）。"
          + (value.restrictedDriveReady ? "已绑定受限授权，调整预算时可留空复用。" : "");
      } else {
        mappingEl.textContent = "请连接研究目录。仅采集或查看数据无需启用研究调度。";
      }
    }
    const missingEl = $("v4MissingScopes");
    if (missingEl) {
      const missing = Array.isArray(value.missingScopes) ? value.missingScopes : [];
      const labels = Array.from(new Set(missing.map(formatMissingScope).filter(Boolean)));
      missingEl.hidden = labels.length === 0;
      missingEl.textContent = labels.length
        ? "缺少研究目录受限权限（不会将整盘读写权限交给研究任务），请补齐：" + labels.join("、")
        : "";
    }
    const form = $("v4Form");
    if (form) {
      const driveInput = form.elements.namedItem("drive");
      if (driveInput) driveInput.required = !value.restrictedDriveReady;
      const dirty = typeof isFormDirty === "function" && isFormDirty(form);
      if (!dirty) {
        const budgetEl = form.elements.namedItem("budget");
        const thresholdEl = form.elements.namedItem("threshold");
        const sessionsEl = form.elements.namedItem("sessions");
        if (budgetEl && value.cuBudgetLimit) budgetEl.value = String(value.cuBudgetLimit);
        if (thresholdEl && value.lowCuThreshold) thresholdEl.value = String(value.lowCuThreshold);
        if (sessionsEl && value.maxConcurrentSessions) sessionsEl.value = String(value.maxConcurrentSessions);
      }
    }
  };
  submit("v4Form", async data => {
    const policy = data.get("policy");
    const driveFile = data.get("drive");
    const driveText = driveFile && driveFile.size ? await file(data, "drive", 49152) : "";
    await request("research-save", {
      drive: driveText, email:data.get("email"), sessions:Number(data.get("sessions")),
      policy:policy && policy.size ? await file(data,"policy",32768) : "", authorization:data.has("authorization"),
      budget:data.get("budget"), threshold:data.get("threshold"), key:data.get("key")
    });
    return "已保存调度配置，保持停派。请先做离线预检。";
  });
  click("v4Probe", async () => {
    await request("research-preflight");
    return "本地预检通过，实际授权和运行情况请查看上方状态。";
  });
  submit("v4Enable", async data => {
    await request("research-enable", {key:data.get("key")});
    return "已请求启用，请等待状态更新。";
  });
  click("v4Pause", async () => {
    await request("research-disable");
    return "已保存停派指令，请继续核对在途任务、结果与回收记录。";
  });
})();
