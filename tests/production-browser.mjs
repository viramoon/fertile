// Exercise the packaged frontend and Web process with no substituted HTTP responses.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const require = createRequire(new URL('../frontend/package.json', import.meta.url));
const { chromium } = require('playwright');
const root = process.env.FERTILE_ROOT;
const release = JSON.parse(readFileSync(join(root, 'current/manifest.json'), 'utf8'));
const settings = readFileSync(join(root, 'config/runtime.env'), 'utf8');
assert.match(settings, /^FERTILE_MARKET_SOURCE=replay$/m);
const [, port] = settings.match(/^WEB_PORT=(\d+)$/m);
const origin = 'http://127.0.0.1:' + port;
const browser = await chromium.launch({
  executablePath: process.env.CHROME_BIN,
  args: [
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    '--no-proxy-server',
    '--disable-background-networking',
  ],
});
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  const failures = [];
  page.setDefaultTimeout(20000);
  page.on('pageerror', (error) => failures.push(error.name));
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== origin) {
      failures.push('external request');
      return route.abort();
    }
    return route.continue();
  });
  const [capabilities, response] = await Promise.all([
    page.waitForResponse(origin + '/api/v1/me/capabilities'),
    page.goto(origin + '/dashboard'),
  ]);
  assert.equal(response.status(), 200);
  assert.equal(capabilities.status(), 200);
  assert.equal((await capabilities.json()).subject, 'anonymous');
  await page.getByRole('heading', { name: '仪表盘', level: 1 }).waitFor();
  await page.getByRole('button', { name: '建立管理员会话' }).waitFor();
  const nav = page.getByRole('navigation', { name: '主导航' });
  await nav.getByRole('button', { name: '数据链路与运维' }).click();
  const [posts] = await Promise.all([
    page.waitForResponse((r) => new URL(r.url()).pathname === '/api/v1/blog/posts'),
    nav.getByRole('link', { name: '博客' }).click(),
  ]);
  await page.getByRole('heading', { name: '博客' }).waitFor();
  assert.equal(posts.status(), 200);
  await page.reload();
  await page.getByRole('heading', { name: '博客' }).waitFor();
  const status = await page.evaluate(async () => {
    const response = await fetch('/api/v1/system/status', { redirect: 'error' });
    if (!response.ok) throw Error('system status is unavailable');
    return response.json();
  });
  assert.equal(status.web.commit, release.components.web);
  assert.equal(status.web.version, release.fertile_version);
  assert.equal(status.database.ok, true);
  assert.equal(status.finance.ok, true);
  assert.equal(status.market.source, 'replay');
  assert.deepEqual(failures, []);
  console.log('PASS packaged Chromium, guest navigation, deep links and live loopback status');
} finally {
  await browser.close();
}
