// Real local setup listener. Fail on any network or execution request.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { createConnection } from 'node:net';
import { randomBytes } from 'node:crypto';
const { chromium } = createRequire(new URL('../frontend/package.json', import.meta.url))('playwright');
const {port,key,holder} = JSON.parse(readFileSync(0,'utf8'));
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
  assert.equal(await form.locator('[name="drive_colab_enabled"]').count(),0);
  const field=name=>form.locator('[name="'+name+'"]');
  const provider=field('databento'), equity=field('asset_source_equity');
  const mode=field('eq_mini_mode'), start=field('eq_mini_start');
  const daily=field('eq_daily'), dailyStart=field('eq_daily_start');
  const mbp=field('eq_tick_mbp1_mode'), trades=field('eq_tick_trades_mode');
  const chooseEquity=async source=>{
    await equity.selectOption(source);
    assert.equal(await provider.isChecked(),source==='databento');
    assert.equal(await mode.isVisible(),source==='databento');
  };
  for(const name of ['eq_mini','eq_live','eq_start','eq_mini_live_only','eq_l1','eq_unmetered',
                     'eq_archive','eq_cross_device','eq_hosted_colab']) {
    assert.equal(await field(name).count(),0);
  }
  assert.equal(await equity.inputValue(),'');
  assert.equal(await mode.inputValue(),'off');
  assert.equal(await start.inputValue(),'');
  assert.equal(state.production.mini_default_start,'2023-03-28');
  await chooseEquity('databento');
  assert.equal(await mode.inputValue(),'live_and_history');
  assert.equal(await start.inputValue(),'2023-03-28');
  assert.ok(!await daily.isChecked());
  assert.equal(await dailyStart.inputValue(),'');
  for(const tick of [mbp,trades]) {
    assert.equal(await tick.inputValue(),'off');
    assert.deepEqual(await tick.evaluate(select=>
      Array.from(select.options,option=>[option.value,option.disabled])
    ),[['off',false],['live',false],['history',true],['live_and_history',true]]);
  }
  await chooseEquity('');
  assert.equal(await start.inputValue(),'');
  assert.equal(await mode.inputValue(),'off');
  await chooseEquity('databento');
  await mbp.selectOption('live');
  assert.equal(await trades.inputValue(),'off');
  await mbp.selectOption('off');
  await mode.selectOption('live_only');
  assert.equal(await start.inputValue(),'');
  await daily.check();
  await dailyStart.fill('2019-01-02');
  assert.equal(await start.inputValue(),'');
  await mode.selectOption('off');
  assert.equal(await dailyStart.inputValue(),'2019-01-02');
  await mode.selectOption('history_only');
  assert.equal(await start.inputValue(),'2023-03-28');
  await start.fill('2025-01-01');
  await field('eq_mini_end_mode').selectOption('fixed');
  await field('eq_mini_end').fill('2025-07-03');
  assert.equal(await field('eq_daily_end_mode').inputValue(),'continuous');
  const beforeSave=await submit('#refresh','status');
  await page.locator('#message').filter({hasText:'状态已更新'}).waitFor();
  assert.ok(!beforeSave.production.databento && !beforeSave.production.eq_live);
  assert.equal(await start.inputValue(),'2025-01-01');
  await chooseEquity('');
  await chooseEquity('databento');
  assert.equal(await mode.inputValue(),'history_only');
  assert.equal(await start.inputValue(),'2025-01-01');
  assert.equal(await field('eq_mini_end').inputValue(),'2025-07-03');
  assert.equal(await dailyStart.inputValue(),'2019-01-02');
  await field('eq_mini_end_mode').selectOption('continuous');
  await daily.uncheck();
  await dailyStart.fill('');
  await mode.selectOption('off');
  await start.fill('');
  await provider.uncheck();
  assert.equal(await equity.inputValue(),'');
  await chooseEquity('databento');
  assert.equal(await mode.inputValue(),'off');
  assert.equal(await start.inputValue(),'');
  await chooseEquity('');
  const requests=form.locator('[name="market_requests_enabled"]');
  const reserve=form.locator('[name="market_requests_new_history"]');
  assert.ok(await reserve.isDisabled());
  await requests.check();
  await reserve.check();
  assert.ok(await reserve.isChecked());
  await form.locator('[name="market_requests_priority"]').fill("8");
  await field('asset_source_option').selectOption('thetadata');
  await field('theta').selectOption('standard');
  await form.locator('[name="budget_gib"]').fill('16');
  await field('asset_source_indi').selectOption('ibkr');
  assert.ok(await field('ib').isChecked());
  assert.equal(await field('asset_source_futures').inputValue(),'');
  await field('asset_source_futures').selectOption('ibkr');
  await form.locator('[name="vx"]').check();
  await form.locator('[name="indexes"][value="VIX"]').check();
  for(const width of [1250,375]){
    await page.setViewportSize({width,height:800});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  }
  await requests.uncheck();
  assert.ok(await reserve.isDisabled() && !(await reserve.isChecked()));
  const updated=await submit('#collectForm button.primary.wide','production');
  assert.ok(!updated.production.databento && !updated.production.eq_mini && !updated.production.eq_live);
  assert.equal(updated.production.eq_start,'');
  assert.equal(updated.production.eq_mini_mode,'off');
  assert.equal(updated.production.eq_mini_start,'');
  assert.equal(updated.production.eq_daily_start,'');
  assert.equal(updated.production.eq_tick_mbp1_mode,'off');
  assert.equal(updated.production.eq_tick_trades_mode,'off');
  assert.deepEqual(updated.production.asset_sources,{
    equity:'',option:'thetadata',indi:'ibkr',futures:'ibkr',
  });
  assert.equal(updated.production.market_requests_priority,8);
  assert.equal(updated.production.theta,'standard');
  assert.deepEqual(updated.production.indexes,['VIX']);
  assert.ok(updated.production.vx && updated.production.ib && !updated.orders && !updated.signals);
  assert.equal(updated.production.budget_gib,16);
  const saved=await submit('#refresh','status');
  assert.deepEqual(saved.production.asset_sources,updated.production.asset_sources);
  assert.equal(saved.production.eq_mini_mode,'off');
  assert.equal(saved.production.theta,'standard');
  assert.equal(saved.production.budget_gib,16);
  await submit('#logout','logout');
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  // Emulate the same-site gateway only. The form, private host socket, confirmation,
  // revision, local files and state transitions are real. Python replaces the relay.
  {
    const admin=await browser.newPage({viewport:{width:375,height:844}});
    admin.setDefaultTimeout(8000);
    admin.on('pageerror',e=>errors.push(e.name));
    const binding=randomBytes(32).toString('hex');
    const account={host:'smtp.example.test',username:'synthetic-user',password:'synthetic-pass',
      from:'sender@example.test',to:'owner@example.test'};
    const operations=[];
    await admin.route('**/*',async route=>{
      const req=route.request(), url=new URL(req.url());
      if(url.origin!==origin) return route.abort();
      if(url.pathname==='/api/v1/me/capabilities')
        return route.fulfill({json:{subject:'admin',csrf_token:'fixture'}});
      if(url.pathname==='/manage/production/action'){
        const body=req.postDataJSON();
        assert.equal(req.headers()['x-csrf-token'],'fixture');
        if(body.action!=='status'){
          assert.ok(body.confirmation===key);
          if(body.action==='production'){
            const {operation,account:submitted}=body.args.smtp;
            if(operation==='save') assert.deepEqual(submitted,{...account,tls:'starttls',port:587});
            operations.push(operation);
          } else {
            assert.equal(body.action,'remove-credential');
            assert.deepEqual(body.args,{source:'smtp'});
            operations.push('remove');
          }
        }
        const reply=await new Promise((resolve,reject)=>{
          const socket=createConnection(holder);
          let result='';
          socket.on('error',reject).on('data',chunk=>{result+=chunk;}).on('end',()=>resolve(result));
          socket.end(JSON.stringify({confirmation:null,...body,binding}));
        });
        assert.ok(![key,...Object.values(account)].some(value=>reply.includes(value)));
        assert.ok(JSON.parse(reply).status);
        return route.fulfill({contentType:'application/json',body:reply});
      }
      const asset=url.pathname.replace(/^\/manage\/production\//,'');
      if(['','setup.js','setup.css','research.js'].includes(asset))
        return route.fulfill({response:await route.fetch({url:origin+'/'+asset})});
      return route.abort();
    });
    await admin.goto(origin+'/manage/production/');
    await admin.locator('#smtpRow').waitFor();
    const confirm=async button=>{
      await admin.click(button);
      await admin.fill('#reconfirmForm input',key);
      const reply=admin.waitForResponse(r=>r.url().endsWith('/action') && r.request().postDataJSON().action!=='status');
      await admin.click('#reconfirmForm button[value="confirm"]');
      await reply;
    };
    for(const [field,value] of Object.entries(account)) await admin.fill('#smtpForm [name="'+field+'"]',value);
    await admin.selectOption('#smtpForm select','starttls');
    assert.ok(await admin.isDisabled('#smtpTest'));
    await confirm('#smtpForm button');
    await admin.locator('#smtpTest:enabled').waitFor();
    assert.ok(await admin.isDisabled('#smtpApply'));
    assert.equal(await admin.inputValue('#smtpForm [name="password"]'),'');
    await confirm('#smtpTest');
    await admin.click('#refresh');
    await admin.locator('#smtpApply:enabled').waitFor();
    await confirm('#smtpApply');
    await admin.locator('#smtpState.ok').waitFor();
    assert.ok(await admin.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await admin.selectOption('#removeCredential select','smtp');
    await confirm('#removeCredential button');
    await admin.locator('#smtpState').filter({hasText:'未配置'}).waitFor();
    assert.deepEqual(operations,['save','test','apply','remove']);
    assert.equal(await admin.evaluate(()=>localStorage.length+sessionStorage.length),0);
    await admin.close();
  }
  // Exercise the HTTPS entry point's browser state with the same setup assets
  // and a synthetic Web session. Hold DELETE so both tabs must clear first.
  for(const lost of [false,true]){
    const context=await browser.newContext();
    const tabs=await Promise.all([context.newPage(),context.newPage()]);
    let finish,started;
    const deleting=new Promise(resolve=>{started=resolve;});
    const resume=new Promise(resolve=>{finish=resolve;});
    let signedIn=true;
    await context.route('**/*',async route=>{
      const req=route.request(), url=new URL(req.url());
      if(url.origin!==origin) return route.abort();
      if(url.pathname==='/') return route.fulfill({contentType:'text/html',body:'guest'});
      if(url.pathname==='/api/v1/me/capabilities') {
        return route.fulfill({json:signedIn?{subject:'admin',csrf_token:'synthetic'}:{subject:'anonymous'}});
      }
      if(url.pathname==='/api/v1/admin/session' && req.method()==='DELETE'){
        if(req.headers()['x-csrf-token']!=='synthetic') errors.push('missing session binding');
        started();
        await resume;
        if(lost) return route.abort();
        signedIn=false;
        return route.fulfill({status:204});
      }
      if(url.pathname==='/manage/production/action' && req.postDataJSON().action==='status')
        return route.fulfill({json:{status:state}});
      const asset=url.pathname.replace(/^\/manage\/production\//,'');
      if(['','setup.js','setup.css','research.js'].includes(asset))
        return route.fulfill({response:await route.fetch({url:origin+'/'+asset})});
      return route.abort();
    });
    for(const tab of tabs){
      tab.setDefaultTimeout(8000);
      tab.on('pageerror',e=>errors.push(e.name));
      await tab.goto(origin+'/manage/production/');
      await tab.locator('#console').waitFor();
      await tab.fill('#thetaForm input','example-in-flight');
    }
    try {
      await tabs[0].click('#logout',{noWaitAfter:true});
      await deleting;
      for(const tab of tabs){
        await tab.locator('#console').waitFor({state:'hidden'});
        assert.equal(await tab.inputValue('#thetaForm input'),'');
      }
    } finally { finish(); }
    for(const tab of tabs){
      await tab.waitForURL(origin+'/');
      assert.equal(await tab.evaluate(()=>sessionStorage.getItem('fertile.logout.pending')),lost?'1':null);
    }
    await context.close();
  }
  assert.deepEqual(errors,[]);
  console.log('PASS desktop and 375px production configuration without providers');
} finally {
  await browser.close();
}
