// Isolated administration page and real loopback API. The synthetic token stays on stdin.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { randomBytes } from 'node:crypto';

const require = createRequire(new URL('../frontend/package.json', import.meta.url));
const { chromium } = require('playwright');
const { port, key, digest, target } = JSON.parse(readFileSync(0, 'utf8'));
const origin = 'http://127.0.0.1:' + port;
const browser = await chromium.launch({
  executablePath: process.env.CHROME_BIN,
  args: ['--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--no-proxy-server', '--disable-background-networking'],
});
try {
  const page = await browser.newPage({ viewport: { width: 1240, height: 900 } });
  const failures = [];
  const sample = randomBytes(24).toString('hex');
  const allowed = new Set(['login', 'status', 'ibkr', 'theta', 'logout']);
  let pauseRefresh = false;
  let resumeRefresh;
  const pause = new Promise(resolve => { resumeRefresh = resolve; });
  page.setDefaultTimeout(15000);
  page.on('pageerror', error => failures.push(error.name));
  page.on('dialog', async d => d.accept());
  await page.route('**/*', async route => {
    const req = route.request();
    if (new URL(req.url()).origin !== origin ||
        (req.method() === 'POST' && !allowed.has(req.postDataJSON().action))) {
      failures.push('unexpected request');
      return route.abort();
    }
    if (req.method() === 'POST' && req.postDataJSON().action === 'status' && pauseRefresh) {
      await pause;
      return route.abort();
    }
    return route.continue();
  });
  await page.goto(origin);
  async function submit(button, action) {
    const [reply] = await Promise.all([
      page.waitForResponse(r => r.url() === origin+'/api' && r.request().postDataJSON().action === action),
      page.click(button)
    ]);
    assert.equal(reply.status(), 200);
    const raw = await reply.text();
    assert.ok(!raw.includes(key) && !raw.includes(sample));
    return JSON.parse(raw);
  }
  await page.fill('#auth input', key);
  const auth = await submit('#auth button', 'login');
  assert.equal(auth.status.mode, 'paper');
  await page.click('[data-tab="strategy"]');
  await page.locator('#planInfo').waitFor();
  assert.equal(await page.textContent('#target'), target);
  assert.equal(await page.textContent('#planDigest'), digest);
  assert.match(await page.textContent('#risk'), /50\.01/);
  assert.ok(await page.isDisabled('#arm'));
  assert.ok(await page.isDisabled('#probe'));
  await page.setViewportSize({width: 390, height: 844});
  for (const tab of ['strategy', 'history', 'connections']) {
    await page.click('[data-tab="'+tab+'"]');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
  await page.fill('#thetaForm input', sample);
  const theta = await submit('#thetaForm button', 'theta');
  assert.ok(theta.status.theta && await page.inputValue('#thetaForm input') === '');
  await page.check('input[value="live"]');
  await page.fill('#broker input[name="account"]', 'U' + String(200 + 55));
  await page.fill('#broker input[name="username"]', 'synthetic');
  await page.fill('#broker input[name="password"]', sample);
  const updated = await submit('#broker button', 'ibkr');
  assert.equal(updated.status.mode, 'live');
  assert.equal(updated.status.failure, 'rebind');
  assert.ok(!updated.status.orders && !updated.status.signals && !updated.status.selected);
  await page.click('[data-tab="strategy"]');
  await page.locator('#planInfo').waitFor({state: 'hidden'});
  assert.ok(await page.isDisabled('#start') && await page.isDisabled('#arm'));
  assert.equal(await page.evaluate(() => localStorage.length + sessionStorage.length), 0);
  // Hold a refresh in flight. It must never swallow the next operator click.
  pauseRefresh = true;
  await Promise.all([
    page.waitForRequest(r => r.url() === origin+'/api' && r.postDataJSON().action === 'status'),
    page.click('#refresh'),
  ]);
  try {
    await submit('#logout', 'logout');
  } finally {
    resumeRefresh();
  }
  await page.locator('#login').waitFor();
  assert.deepEqual(failures, []);
  console.log('PASS console login, exact limits, desktop and mobile, account change and logout');
} finally {
  await browser.close();
}
