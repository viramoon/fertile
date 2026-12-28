"use strict";
(() => {
  const legacy = $("researchSettings")?.closest(".row")?.querySelector("h2");
  if (legacy) legacy.textContent = "旧版 Drive 任务 · v1 历史兼容";
  const descriptions = {
    unconfigured: "请先配置授权与预算",
    paused: "已请求停派",
    awaiting_restart: "等待隔离服务应用配置",
    missing_or_stale: "未收到有效的调度心跳，检查系统服务与 Colab 身份",
    health_or_budget: "请核对生产健康度、剩余预算和回收记录",
    program_required: "当前构建或计划尚未绑定获准程序，不能实算",
    grant_required: "缺少有效的独立计算许可",
    license_required: "请核对输入和云端计算授权",
    verification_failed: "核验未通过，请核对计划、计算证明和回收结果",
    reconcile: "请核对在途任务、结果读回和计量",
    meter_pending: "已有释放凭据，仍需核实独立计量",
    release_unknown: "远端资源释放或计量尚未核实",
    unreadable: "配置或账本不可读"
  };
  Object.assign(errors, {
    research_preflight: "预检未通过，请核对目录、账号、程序环境和有效策略额度。",
    research_budget: "预算须大于低余额阈值，最多保留六位小数。并发数须在 1 至 8 之间。",
    reconcile_research: "请先停派，核对在途任务、结果回读、资源释放和独立计量。",
    research_service: "隔离服务未能启动，已保持停派。请检查系统单元和主机启动权限。",
    colab_identity: "请填写已获授权的专用 Colab 账号邮箱。"
  });
  globalThis.renderResearch = value => {
    $("v4Tab").hidden = !value;
    if (!value) {
      text("v4State", "");
      text("v4Reason", "");
      $("v4").hidden = true;
      return;
    }
    const stages = [value.saved ? "已保存" : "未保存", value.enabled ? "请求启用" : "未启用",
      value.effective ? "已应用" : "待确认", value.accepting ? "接收计划" : "未确认接单"];
    text("v4State", stages.join(" · ") + "。活动会话 " + (value.active ?? "未知")
      + "，待结算 " + (value.unsettled ?? "未知")
      + "。本轮核验通过 " + (value.verified ?? "未知") + "，阻断 " + (value.blocked ?? "未知")
      + "。最近对账 " + (value.at ?? "未知"));
    text("v4Reason", value.reasons.map(key => descriptions[key]).filter(Boolean).join("。"));
  };
  submit("v4Form", async data => {
    const policy = data.get("policy");
    await request("research-save", {
      drive: await file(data,"drive",49152), email:data.get("email"), sessions:Number(data.get("sessions")),
      policy:policy.size ? await file(data,"policy",32768) : "", authorization:data.has("authorization"),
      budget:data.get("budget"), threshold:data.get("threshold"), key:data.get("key")
    });
    return "已保存调度配置，保持停派。请先做离线预检。";
  });
  click("v4Probe", async () => {
    await request("research-preflight");
    return "本地预检通过，实际授权和运行情况请看调度回读。";
  });
  submit("v4Enable", async data => {
    await request("research-enable", {key:data.get("key")});
    return "已请求启用，请等待服务回读。";
  });
  click("v4Pause", async () => {
    await request("research-disable");
    return "停派指令已保存，请继续核对在途、结果和回收记录。";
  });
})();
