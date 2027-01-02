// Run against an isolated holder service. No external URLs or real credentials.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { createConnection } from 'node:net';
import { randomBytes } from 'node:crypto';
const { chromium } = createRequire(new URL('../frontend/package.json', import.meta.url))('playwright');
const { port, key, holder } = JSON.parse(readFileSync(0,'utf8'));
const origin = 'http://127.0.0.1:' + port;
const binding = randomBytes(32).toString('hex');
const browser = await chromium.launch({
  executablePath: process.env.CHROME_BIN,
  args: ['--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1','--no-proxy-server','--disable-background-networking'],
});
try {
  const view = await browser.newPage({viewport:{width:1280,height:840}});
  const errors=[];
  view.setDefaultTimeout(9500);
  view.on('pageerror',e=>errors.push(e.name));
  view.on('dialog',d=>d.accept());
  await view.route('**/*',async route=>{
    const request=route.request(), url=new URL(request.url());
    if(url.origin!==origin){errors.push('outside');return route.abort();}
    if(url.pathname==='/api/v1/me/capabilities')
      return route.fulfill({json:{subject:'admin', csrf_token:'fixture'}});
    if(url.pathname==='/manage/production/action'){
      const json=request.postDataJSON();
      assert.equal(request.headers()['x-csrf-token'],'fixture');
      assert.ok(['status','list','market-intent','market-permission','production'].includes(json.action));
      if(!['status','list'].includes(json.action)) assert.ok(json.confirmation===key);
      const reply=await new Promise((resolve,reject)=>{
        const socket=createConnection(holder);
        let result='';
        socket.on('error',reject).on('data',chunk=>{result+=chunk;}).on('end',()=>resolve(result));
        socket.end(JSON.stringify({confirmation:null,...json,binding}));
      });
      assert.ok(![key,'private-proof-example','fixture-folder','fake-token'].some(s=>reply.includes(s)));
      assert.ok(JSON.parse(reply).status, JSON.parse(reply).error);
      return route.fulfill({contentType:'application/json',body:reply});
    }
    const asset=url.pathname.replace(/^\/manage\/production\//,'');
    if(['','setup.js','setup.css','research.js'].includes(asset))
      return route.fulfill({response:await route.fetch({url:origin+'/'+asset})});
    return route.abort();
  });
  const confirm=async button=>{
    await view.click(button);
    await view.fill('#reconfirmForm input',key);
    const reply=view.waitForResponse(r=>r.url().endsWith('/action')&&r.request().postDataJSON().action!=='status');
    await view.click('#reconfirmForm button[value="confirm"]');
    await reply;
  };
  await view.goto(origin+'/manage/production/');
  await view.click('#collectionTab');
  await view.locator('#intentPanel').waitFor();
  assert.equal(await view.locator('[name=eq_summary]').count(),0);
  assert.equal(await view.locator('#permissionsPanel').count(),0);
  assert.equal(await view.inputValue('[name=eq_mini_mode]'),'history_only');
  assert.equal(await view.inputValue('[name=eq_mini_start]'),'2024-01-01');
  assert.match(await view.textContent('#marketCapabilities'),/MINI 1m/);
  assert.match(await view.textContent('#marketRequestsStatus'), /核对通道配置和采集授权.*导入反馈 1/);
  assert.match(await view.textContent('#intentDiff'), /移除 6E 6J/);
  assert.match(await view.textContent('#intentStatus'), /删行/);
  assert.ok(!await view.isVisible('#initialReferences'));
  assert.ok(!await view.isVisible('[name=ib_futures]'));
  assert.ok(await view.isEnabled('#intentActivate'));
  await view.click('#intentPanel summary');
  assert.match(await view.textContent('#intentReceipts'),/暂无有效/);
  for(const width of [1280,375,320]){
    await view.setViewportSize({width,height:844});
    assert.ok(await view.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  }
  await view.click('#marketTasks summary');
  assert.match(await view.textContent('#marketTasks'),/option_greeks.*1\/3.*missing/);
  await confirm('#marketTasks button');
  assert.ok(await view.locator('#marketTasks button').isDisabled());
  await confirm('#intentRollback');
  await view.locator('#intentStatus').filter({hasText:'已回退'}).waitFor();
  assert.ok(await view.isDisabled('#intentActivate'));
  assert.match(await view.textContent('#intentDiff'), /当前 ES 6E/);
  assert.doesNotMatch(await view.textContent('#intentDiff'), /移除 6E 6J/);
  await confirm('#intentDisable');
  await view.locator('#intentStatus').filter({hasText:'已停用'}).waitFor();
  assert.ok(await view.isDisabled('#intentDisable'));
  assert.ok(await view.isDisabled('#intentRollback'));
  assert.ok(await view.isDisabled('#intentActivate'));
  assert.match(await view.textContent('#intentDiff'), /停用前 ES 6E/);
  await view.selectOption('[name=eq_mini_mode]','live_only');
  await view.check('[name=eq_daily]');
  await view.fill('[name=eq_daily_start]','2024-01-01');
  await confirm('#collectForm button.primary.wide');
  await view.locator('#marketCapabilities').filter({hasText:'SUMMARY 1d'}).waitFor();
  assert.doesNotMatch(await view.textContent('#marketCapabilities'),/MINI 1m|SUMMARY 1m/);
  assert.equal(await view.inputValue('[name=eq_mini_mode]'),'live_only');
  assert.equal(await view.evaluate(()=>localStorage.length+sessionStorage.length),0);
  assert.deepEqual(errors,[]);
  console.log('PASS private root preview, rollback, and disable on desktop and mobile');
} finally {
  await browser.close();
}
