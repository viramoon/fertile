// Real local setup listener. Fail on any network or execution request.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
const { chromium } = createRequire(new URL('../frontend/package.json', import.meta.url))('playwright');
const {port,key} = JSON.parse(readFileSync(0,'utf8'));
const origin = 'http://127.0.0.1:' + port;
const browser = await chromium.launch({
  executablePath: process.env.CHROME_BIN,
  args: ['--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1', '--no-proxy-server', '--disable-background-networking'],
});
try {
  const page = await browser.newPage({viewport:{width:1250,height:850}});
  page.setDefaultTimeout(12000);
  const errors=[];
  page.on('pageerror',error=>errors.push(error.name));
  page.on('dialog', dialog=>dialog.accept());
  await page.route('**/*', route=>{
    const req=route.request();
    if(new URL(req.url()).origin!==origin ||
      (req.method()==='POST' && !['login','status','production','logout'].includes(req.postDataJSON().action))){
      errors.push('unexpected request');
      return route.abort();
    }
    return route.continue();
  });
  await page.goto(origin);
  assert.match(await page.locator('#login .eyebrow').textContent(),/\bproduction\b/);
  const submit=async (selector,action)=>{
    const [r]=await Promise.all([
      page.waitForResponse(r=>r.url()===origin+'/api' && r.request().postDataJSON().action===action),
      page.click(selector),
    ]);
    assert.equal(r.status(),200);
    const body=await r.text();
    assert.ok(!body.includes(key));
    return JSON.parse(body).status;
  };
  await page.fill('#auth input',key);
  const state=await submit('#auth button','login');
  await page.locator('#console').waitFor({ state: 'visible' });
  assert.match(await page.locator('#console .heading .eyebrow').textContent(),/\bproduction\b/);
  assert.equal(state.production.theta,'off');
  assert.ok(!state.orders && !state.signals && !state.theta);
  await page.click('#collectionTab');
  const form=page.locator('#collectForm');
  const research=form.locator('[name="drive_colab_enabled"]');
  const approval=form.locator('[name="approved_research_data"]');
  assert.equal(state.production.drive_colab_enabled,false);
  assert.ok(!(await research.isChecked()) && !(await approval.isVisible()));
  await research.check();
  assert.ok(await approval.isVisible());
  assert.ok(!(await form.evaluate(el => el.checkValidity())));
  await approval.check();
  await form.locator('select[name="theta"]').selectOption('standard');
  await form.locator('[name="budget_gib"]').fill('16');
  await form.locator('[name="ib"]').check();
  await form.locator('[name="vx"]').check();
  await form.locator('[name="indexes"][value="VIX"]').check();
  for(const width of [1250,375]){
    await page.setViewportSize({width,height:800});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  }
  await research.uncheck();
  assert.ok(!(await approval.isChecked()) && !(await approval.isVisible()));
  const updated=await submit('#collectForm button','production');
  assert.equal(updated.production.drive_colab_enabled,false);
  assert.equal(updated.production.theta,'standard');
  assert.deepEqual(updated.production.indexes,['VIX']);
  assert.ok(updated.production.vx && updated.production.ib && !updated.orders && !updated.signals);
  assert.equal(updated.production.budget_gib,16);
  await submit('#logout','logout');
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  assert.deepEqual(errors,[]);
  console.log('PASS desktop and 375px production configuration without providers');
} finally {
  await browser.close();
}
