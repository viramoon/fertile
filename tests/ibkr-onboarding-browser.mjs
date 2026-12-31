// Offline same-site UI contract. All HTTP responses, aliases and credentials are synthetic.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const require = createRequire(new URL('../frontend/package.json', import.meta.url));
const { chromium } = require('playwright');
const origin = 'https://holder.example.test';
const prefix = '/manage/production/';
const key = 'synthetic-admin-confirmation';
const browser = await chromium.launch({
  executablePath: process.env.CHROME_BIN,
  args: ['--host-resolver-rules=MAP * ~NOTFOUND', '--no-proxy-server', '--disable-background-networking'],
});
try {
  const page = await browser.newPage({viewport:{width:1280,height:900}});
  const failures = [], actions = [];
  const channel = (port) => ({
    armed:false, configured:false, probed:false, simulated:false, entities:[],
    onboarding:{state:'unconfigured',alias:null}, worker:{mode:'off'},
    marketReadOnlyPort:port, executionPort:port+100, subAccountCount:0,
    activeFences:0, quarantinedSymbols:0, liveGrantMinutes:null,
  });
  const state = {
    channels:{paper:channel(4002),live:channel(4001)},
    channelGateways:{paper:'stopped',live:'stopped'},
    gateway:'stopped', revision:'synthetic', marketChannel:null, ibkr:true,
    signals:false,orders:false,mode:'live',legacyMode:'live',source:'ib',ibFeedRetired:true,
    summary:{target:'legacy-plan',plan:'a'.repeat(64),limits:{max_order_usd:'50.01'}},
    sdk:true,selected:true,manualSync:false,
  };
  page.setDefaultTimeout(6000);
  page.on('pageerror', e => failures.push(e.message));
  page.on('dialog', d => d.accept());
  await page.route('**/*',async route => {
    const req=route.request(), url=new URL(req.url());
    if(url.origin!==origin){failures.push('outside');return route.abort();}
    if(url.pathname==='/api/v1/me/capabilities')
      return route.fulfill({json:{subject:'admin',csrf_token:'synthetic-session'}});
    if(url.pathname===prefix+'action'){
      const {action,args,confirmation}=req.postDataJSON();
      assert.equal(req.headers()['x-csrf-token'],'synthetic-session');
      if(action!=='status') actions.push({action,args});
      const selected=state.channels[args.channel];
      if(action==='ibkr-channel') {
        assert.equal(confirmation,key);
        if(args.market) state.mode=state.marketChannel=args.channel;
        else {
          selected.configured=true;
          selected.onboarding.state='waiting_for_2fa';
          state.channelGateways[args.channel]='waiting_for_2fa';
        }
      } else if(action==='probe-channel'){
        selected.onboarding={state:'ready',alias:'verified-'+args.channel};
        selected.entities=[{id:selected.onboarding.alias,enabled:false,children:[]}];
      } else if(action==='login-channel-gateway'){
        selected.onboarding.state='connecting';
        state.channelGateways[args.channel]='startup';
      } else if(action!=='status' && action!=='reconcile') {
        failures.push(action);
        return route.abort();
      }
      return route.fulfill({json:{status:state}});
    }
    const name=url.pathname.slice(prefix.length) || 'index.html';
    if(url.pathname.startsWith(prefix) && ['index.html','setup.js','setup.css','research.js'].includes(name))
      return route.fulfill({path:fileURLToPath(new URL('../deploy/setup/'+name,import.meta.url))});
    failures.push('unknown route');
    return route.abort();
  });
  await page.goto(origin+prefix+'#channels');
  await page.locator('#channelProfile').waitFor();
  assert.equal(await page.getAttribute('[data-tab=channels]','aria-pressed'),'true');
  assert.equal(await page.locator('#broker,#start,#arm,#selectPlan,#probe').count(),0);
  assert.ok(await page.isHidden('#openAccounts') && await page.isDisabled('#setMarketChannel'));
  assert.match(await page.textContent('#marketChannel'), /旧版独立行情/);
  const submit=async (button, action, sensitive=false) => {
    const reply=page.waitForResponse(r=>r.url().endsWith('/action') && r.request().postDataJSON().action===action);
    await page.click(button);
    if(sensitive) {
      await page.fill('#reconfirmForm input',key);
      await page.click('#reconfirmForm [value=confirm]');
    }
    await reply;
    await page.waitForFunction(()=>!document.getElementById('message').textContent.includes('正在处理'));
  };
  const account='#channelProfile [name=account]';
  await page.fill(account,'DU12345');
  await page.selectOption('#channel','live');
  assert.equal(await page.inputValue(account),'');
  await page.fill(account,'Uabc1');
  assert.equal(await page.locator(account).evaluate(input=>input.checkValidity()),false);
  for(const name of ['paper','live']) {
    await page.selectOption('#channel',name);
    const value={mode:name,account:name==='paper'?'DUabC12345':'U12345',
      username:'synthetic-'+name,password:'secret-'+name};
    for(const field of ['account','username','password'])
      await page.fill('#channelProfile [name='+field+']',value[field]);
    await submit('#channelSave','ibkr-channel',true);
    assert.deepEqual(actions.at(-1),{action:'ibkr-channel',args:{channel:name,value}});
    assert.match(await page.textContent('#'+name+'Progress'),/等待手机验证/);
    assert.ok(await page.isDisabled('#channelArm'));
    for(const field of ['account','username','password'])
      assert.equal(await page.inputValue('#channelProfile [name='+field+']'),'');
    assert.ok(!(await page.content()).includes(value.password));
  }
  assert.equal(actions.length,2);
  assert.equal(state.marketChannel,null);
  await submit('#channelLogin','login-channel-gateway');
  assert.deepEqual(actions.at(-1).args,{channel:'live',retry:true});
  assert.match(await page.textContent('#liveProgress'),/正在连接/);
  state.channels.paper.onboarding.state='reconciliation_required';
  state.channelGateways.paper='ready';
  await submit('#refresh','status');
  await page.selectOption('#channel','paper');
  assert.match(await page.textContent('#channelHelp'),/核对原账本/);
  assert.match(await page.textContent('#paperProgress'),/已建账，资金待核验/);
  assert.match(await page.textContent('#channelHelp'),/核验通过前不可分配/);
  await submit('#channelRetry','probe-channel');
  assert.deepEqual(actions.at(-1).args,{channel:'paper',target:''});
  assert.match(await page.textContent('#paperProgress'),/已建账.*verified-paper/);
  assert.match(await page.textContent('#liveProgress'),/正在连接/);
  assert.equal(await page.getAttribute('#openAccounts','href'),'/portfolio?portfolio=subaccounts');
  assert.ok(await page.isVisible('#openAccounts') && await page.isDisabled('#channelArm'));
  assert.equal(await page.inputValue('#channelTarget'),'');
  await submit('#setMarketChannel','ibkr-channel',true);
  assert.deepEqual(actions.at(-1).args,{channel:'paper',market:true});
  assert.match(await page.textContent('#marketChannel'),/Paper/);
  await page.selectOption('#channel','live');
  state.channels.live.onboarding.state='retry';
  state.channelGateways.live='external';
  await submit('#refresh','status');
  await submit('#channelLogin','login-channel-gateway');
  assert.deepEqual(actions.at(-1).args,{channel:'live',retry:false});
  state.channels.live.onboarding.state='disabled';
  state.channelGateways.live='stopped';
  await submit('#refresh','status');
  assert.ok(await page.isHidden('#channelLogin') && await page.isHidden('#channelRetry'));
  for(const width of [1280,390,320]){
    await page.setViewportSize({width,height:844});
    assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  }
  await page.click('[data-tab=strategy]');
  assert.equal(await page.textContent('#target'),'legacy-plan');
  assert.ok(await page.isEnabled('#reconcile'));
  await page.fill('#orderForm [name=account]','U99999');
  await submit('#reconcile','reconcile');
  assert.deepEqual(actions.at(-1).args,{mode:'live',account:'U99999',confirm:'RECONCILE'});
  assert.equal(await page.inputValue('#orderForm [name=account]'),'');
  await page.click('[data-tab=connections]');
  await page.click('#openChannels');
  assert.ok(await page.isVisible('#channelProfile'));
  assert.equal(await page.evaluate(()=>localStorage.length+sessionStorage.length),0);
  assert.deepEqual(failures,[]);
  console.log('PASS IBKR dual onboarding, retry, market selection, and legacy reconciliation');
} finally {
  await browser.close();
}
