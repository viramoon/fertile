// Exercise the built UI against only the throwaway gateway started by
// research_acceptance.py. No browser state, request contents or logs retained.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const { chromium } = createRequire(
  new URL("../frontend/package.json", import.meta.url),
)("playwright");
const input = JSON.parse(readFileSync(0, "utf8"));
assert.match(input.origin, /^http:\/\/127\.0\.0\.1:\d+$/);
const plans = "/api/v1/research/plans";
const session = "/api/v1/admin/session";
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
  let failed = false;
  await context.routeWebSocket("**/*", (socket) => socket.close());
  await context.route("**/*", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin === input.origin) {
      if (request.method() === "GET") return route.continue();
      if (
        request.method() === "POST" &&
        [session, plans, plans + "/preview", plans + "/control"].includes(
          url.pathname,
        )
      ) {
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
  await page.goto(input.origin + "/strategies?library=studies");
  await page.getByLabel("管理令牌", { exact: true }).fill(input.synthetic);
  await click("建立管理员会话");
  if (input.report) {
    await page.getByText(input.report, { exact: true }).waitFor();
    await page.getByText(/仅用于核验合成链路/).waitFor();
    assert(
      await page
        .locator(".studies")
        .evaluate((el) => el.scrollWidth <= el.clientWidth + 1),
    );
    await click("取消计划");
    await click("确认取消");
    await page.getByText(/此版本已取消/).waitFor();
    assert.equal(await button("恢复计划").count(), 0);
    assert.deepEqual(writes, [session, plans + "/control"]);
  } else {
    await click("创建合成示例");
    await click("导入 JSON");
    await page.getByLabel("选择 JSON 文件").setInputFiles({
      name: "synthetic.json",
      mimeType: "application/json",
      buffer: Buffer.from(JSON.stringify(input.document)),
    });
    await page.getByLabel("计划原文").waitFor();
    await click("校验并预览");
    await page.getByText(input.digest, { exact: true }).waitFor();
    await click("确认登记此版本");
    await page.getByText(/已按摘要回读/).waitFor();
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
