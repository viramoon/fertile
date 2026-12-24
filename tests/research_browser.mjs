// Exercise the built UI against only the throwaway gateway started by
// research_acceptance.py. No browser state, request contents or logs retained.
import assert from "node:assert/strict";
import { readFileSync, readSync, writeSync } from "node:fs";
import { createRequire } from "node:module";

const { chromium } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("playwright");
const input = JSON.parse(readFileSync(0, "utf8"));
assert.match(input.origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const plans = "/api/v1/research/plans";
const session = "/api/v1/admin/session";
const logout = "DELETE " + session;
const native = Number.isInteger(input.permissionFd);

// Only fixed progress codes go to the parent. Never report DOM or request data.
const stage = (code) => writeSync(1, code + "\n");

function permission(message) {
  const ack = Buffer.alloc(1);
  assert.equal(writeSync(input.permissionFd, message), 1);
  assert.equal(readSync(input.permissionFd, ack, 0, 1, null), 1);
  assert.equal(ack.toString(), "K");
}

async function checkCard(page, writes, button, click) {
  const card = input.card;
  const projected = card.study_ready === true;
  const current = page.getByRole("region", {
    name: "研究卡 " + card.research_id,
    exact: true,
  });
  const action = (name) => current.getByRole("button", { name });
  const text = (scope, value) =>
    scope.getByText(value, { exact: true }).waitFor();
  const article = async () => {
    stage("article");
    await page.getByLabel("检索正文与文内表").fill("未结算");
    await page.getByLabel("第 1 节第 1 段").waitFor();
    await text(page, "合成观点仅用于验收。未结算的预测暂不计分。");
    await text(current, card.hypothesis);
    await text(current, card.cost_bps);
    await current.getByText("公式、切分与核准映射").click();
    await text(current, card.card_digest);
    await text(current, card.as_of_ns);
    assert.equal(await action("预填真实研究计划").count(), projected ? 1 : 0);
  };
  const row = async (title, number, ...values) => {
    // Both tables have a row filter. While React commits navigation, the
    // previous one can still be visible and editable even after URL change.
    stage(projected && number === 9 ? "prediction-filter" : "history-filter");
    const active = page.locator(".lib-content").filter({
      has: page.getByRole("heading", { name: title, exact: true, level: 2 }),
    });
    await active.getByLabel("原表行号", { exact: true }).fill(String(number));
    stage(projected && number === 9 ? "prediction-row" : "history-row");
    const records = active.getByRole("region", {
      name: title + "明细",
      exact: true,
    });
    await records
      .getByRole("button", {
        name: "展开原表第 " + number + " 行",
        exact: true,
      })
      .click();
    const detail = records.locator(".lib-detail");
    for (const v of values) await text(detail, v);
    assert.equal(await button("确认登记此版本").count(), 0);
    assert.deepEqual(writes, [session]);
  };
  const history = () =>
    row("合成核对表", 6, "7.500%", "9007199254740993", "=1+1");
  const predictions = () =>
    row("合成区间逐期核对", 9, "1672758000000000001", "98.500", "99.500");
  const study = async (name) => {
    stage("open-study");
    await action(name).click();
    await page.waitForURL(input.origin + "/strategies?library=studies");
  };
  const linked = () => study("查看关联计划与报告");
  await article();
  if (!input.report) {
    stage("history-link");
    await action(/原表 · 合成核对表 · A6:D7@5/).click();
    await history();
    if (projected) {
      stage("prediction-link");
      await action(/原表 · 合成区间逐期核对 · A9:F38@8/).click();
      await predictions();
    }
    await study(projected ? "预填真实研究计划" : "预填合成模拟");
    const preview = page.getByRole("region", { name: "已校验的预览" });
    const consent = page.getByRole("checkbox", { name: /本人已核对/ });
    const expected = [session];
    if (native) {
      assert(projected);
      const spec = JSON.parse(input.document.content);
      const field = (name) => page.locator("[name=" + name + "]");
      const form = async () => {
        stage("native-form");
        for (const key of [
          "cost_bps",
          "version",
          "research_id",
          "train",
          "validation",
        ]) {
          assert.equal(await field(key).inputValue(), String(spec[key]));
          assert(await field(key).evaluate((el) => el.readOnly));
        }
        await text(page, spec.card_digest);
        await field("snapshot").fill(spec.snapshot);
        await field("expires_at").fill(
          new Date(spec.expires_at * 1000).toISOString().slice(0, 16),
        );
        await field("lookbacks").fill(spec.lookbacks.join(","));
        await field("trials").fill(String(spec.trials));
      };
      const confirmPreview = async () => {
        stage("preview");
        await click("校验并预览");
        await text(preview, input.digest);
        expected.push(plans + "/preview");
        assert.deepEqual(writes, expected);
        assert(!(await consent.isChecked()));
        assert(await button("确认登记此版本").isDisabled());
        await consent.check();
      };
      await form();
      await confirmPreview();
      stage("edit-after-preview");
      await field("priority").fill(String((spec.priority + 1) % 10));
      await preview.waitFor({ state: "detached" });
      await field("priority").fill(String(spec.priority));
      await confirmPreview();
      stage("revoke");
      permission("-");
      await click("确认登记此版本");
      await preview.waitFor({ state: "detached" });
      assert.deepEqual(writes, expected);
      stage("renew");
      permission("+");
      await page.goto(input.origin + "/research-library?view=opinion");
      await study("预填真实研究计划");
      await form();
    } else {
      stage("json-import");
      await click("导入 JSON");
      await page.getByLabel("计划原文").fill(input.document.content);
    }
    assert.deepEqual(writes, expected);
    stage("preview");
    await click("校验并预览");
    await text(
      page.getByRole("region", { name: "已校验的预览" }),
      input.digest,
    );
    assert(!(await consent.isChecked()));
    assert(await button("确认登记此版本").isDisabled());
    expected.push(plans + "/preview");
    assert.deepEqual(writes, expected);
    stage("register");
    await consent.check();
    await click("确认登记此版本");
    await page.getByText(/已按摘要回读/).waitFor();
    assert.deepEqual(writes, [...expected, plans]);
  } else {
    await linked();
    stage("report");
    const report = page.getByRole("region", { name: "事件验收报告" });
    await text(report, input.report);
    await report
      .getByText(projected ? /独立复算已回读/ : /合成模拟只验证流程/)
      .waitFor();
    await report
      .getByText("成本 " + card.cost_bps + " 基点", { exact: false })
      .waitFor();
    await report.getByText("核对输入、留出和代码").click();
    for (const field of [
      "source_sha256",
      "development_sha256",
      "holdout_sha256",
      "code_sha256",
    ]) {
      await text(report, input.finding[field]);
    }
    stage("return-table");
    await page
      .getByRole("button", {
        name: projected
          ? /回到原表 · 合成区间逐期核对 · A9:F38@8/
          : /回到原表 · 合成核对表 · A6:D7@5/,
      })
      .click();
    if (projected) await predictions();
    else await history();
    await linked();
    stage("return-article");
    await page.getByRole("button", { name: /回到原文 · 合成观点/ }).click();
    await article();
    assert.deepEqual(writes, [session]);
  }
  stage("logout");
  await click("退出管理员会话");
  await text(page, "管理员会话已退出。");
  await page.goBack();
  await text(page, "此页面需要 web 管理员会话。");
  for (const v of [
    card.hypothesis,
    card.card_digest,
    input.digest,
    "9007199254740993",
  ]) {
    assert.equal(await page.getByText(v).count(), 0);
  }
  assert.equal(
    await page.evaluate(() => sessionStorage.length + localStorage.length),
    0,
  );
  assert.deepEqual(
    writes,
    input.report
      ? [session, logout]
      : [
          session,
          ...Array(native ? 3 : 1).fill(plans + "/preview"),
          plans,
          logout,
        ],
  );
}

stage("launch");
const browser = await chromium.launch({
  executablePath: input.browser,
  args: [
    "--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE 127.0.0.1",
    "--no-proxy-server",
  ],
});
const context = await browser.newContext({
  viewport: { width: input.report ? 360 : 1280, height: 880 },
  timezoneId: "UTC",
  locale: "zh-CN",
  serviceWorkers: "block",
  acceptDownloads: false,
});

try {
  const writes = [];
  let lastPreview;
  let failed = false;
  await context.routeWebSocket("**/*", (socket) => socket.close());
  await context.route("**/*", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin === input.origin) {
      if (request.method() === "GET") return route.continue();
      if (
        input.card &&
        request.method() === "DELETE" &&
        url.pathname === session
      ) {
        writes.push(logout);
        return route.continue();
      }
      if (
        request.method() === "POST" &&
        [session, plans, plans + "/preview", plans + "/control"].includes(
          url.pathname,
        )
      ) {
        if (input.card && url.pathname !== session) {
          const content = request.postDataJSON()?.content;
          if (native) {
            // The form serializes the same typed request in UI field order.
            assert.deepEqual(
              JSON.parse(content),
              JSON.parse(input.document.content),
            );
            if (url.pathname === plans + "/preview") lastPreview = content;
            else assert.equal(content, lastPreview);
          } else if (content !== input.document?.content) {
            failed = true;
            return route.abort();
          }
        }
        writes.push(url.pathname);
        return route.continue();
      }
    }
    failed = true;
    return route.abort();
  });
  const page = await context.newPage();
  page.setDefaultTimeout(20000);
  page.on("pageerror", () => {
    failed = true;
  });
  const button = (name) => page.getByRole("button", { name, exact: true });
  const click = (name) => button(name).click();
  stage("login");
  await page.goto(
    input.origin +
      (input.card
        ? "/research-library?view=opinion"
        : "/strategies?library=studies"),
  );
  await page.getByLabel("管理令牌", { exact: true }).fill(input.synthetic);
  await click("建立管理员会话");
  if (input.card) {
    await checkCard(page, writes, button, click);
  } else if (input.report) {
    stage("report");
    await page.getByText(input.report, { exact: true }).waitFor();
    await page.getByText(/仅用于核验合成链路/).waitFor();
    assert(
      await page
        .locator(".studies")
        .evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
    );
    stage("control");
    await click("取消计划");
    await click("确认取消");
    await page.getByText(/此版本已取消/).waitFor();
    assert.equal(await button("恢复计划").count(), 0);
    assert.deepEqual(writes, [session, plans + "/control"]);
  } else {
    stage("json-import");
    await click("创建合成示例");
    await click("导入 JSON");
    await page.getByLabel("选择 JSON 文件").setInputFiles({
      name: "synthetic.json",
      mimeType: "application/json",
      buffer: Buffer.from(JSON.stringify(input.document)),
    });
    await page.getByLabel("计划原文").waitFor();
    stage("preview");
    await click("校验并预览");
    await page.getByText(input.digest, { exact: true }).waitFor();
    stage("register");
    await click("确认登记此版本");
    await page.getByText(/已按摘要回读/).waitFor();
    stage("control");
    await click("暂停计划");
    await click("确认暂停");
    await page.getByText(/已回读控制记录/).waitFor();
    await click("恢复计划");
    await click("确认恢复");
    await button("暂停计划").waitFor();
    assert.deepEqual(writes, [
      session,
      plans + "/preview",
      plans,
      plans + "/control",
      plans + "/control",
    ]);
  }
  assert.equal(failed, false);
} finally {
  await context.close();
  await browser.close();
}
