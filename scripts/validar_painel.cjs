'use strict';
const fs=require('node:fs'), vm=require('node:vm'), path=require('node:path'), assert=require('node:assert/strict');
const {chromium}=require(path.join(process.env.LOCALAPPDATA,'hermes/tools/ui-check/node_modules/playwright-core'));
const html=fs.readFileSync('dashboard.html','utf8');
const origin='https://teste.invalid/';
const filter=process.argv.includes('--filtro') || html.includes('historyStatus');
async function check(browser,width){
 const ctx=await browser.newContext({viewport:{width,height:900},offline:true,serviceWorkers:'block',acceptDownloads:false});
 const errors=[], calls=[];
 try {
  await ctx.routeWebSocket('**/*',s=>s.close());
  await ctx.route('**/*',async r=>{
   const q=r.request(),u=q.url();
   if(u===origin)return r.fulfill({contentType:'text/html; charset=utf-8',body:html,headers:{'Content-Security-Policy':"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'self'; form-action 'none'; base-uri 'none'"}});
   if(u===origin+'api/status')return r.fulfill({json:{github:{},ollama:{models:[]},orca:{agents:[]},gpu:{},hermes:{}}});
   if(u!==origin+'api/control')return r.abort();
   const {action,status='all'}=q.postDataJSON();
   if(action==='overview')return r.fulfill({json:{projects:['demo'],metrics:{quotas:[]},usage:{counts:{},recent:[]},installed:[]}});
   if(action==='workers')return r.fulfill({json:{workers:[]}});
   if(action!=='poll')return r.abort();
   calls.push(status);
   const history=['done','failed'].filter(k=>status==='all'||k===status).map(k=>({status:k,id:k+'1234567',started:10,finished:11,files:[]}));
   if(status==='failed')await new Promise(resolve=>setTimeout(resolve,480));
   return r.fulfill({json:{history,reply:''}});
  });
  const p=await ctx.newPage();p.setDefaultTimeout(3500);
  p.on('pageerror',e=>errors.push(e.message.slice(0,110)));
  await p.goto(origin);
  for(const tab of ['models','usage','projects','home','agents']){
   await p.click('[data-page="'+tab+'"]');
   await p.locator(tab==='home'?'#overview':'#'+tab+'Panel').waitFor({state:'visible'});
   assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),'overflow '+tab);
  }
  const t=p.locator('#timeline');
  await t.getByText(/#done1234/).first().waitFor();
  if(filter){
   const s=p.locator('#historyStatus');
   await s.waitFor();
   assert(await s.evaluate(e=>e.labels.length||e.getAttribute('aria-label')||e.getAttribute('aria-labelledby')),'missing accessible name');
   const initial=await t.innerText();
   await s.selectOption('unknown');
   await p.waitForTimeout(400);
   assert(calls.includes('unknown'),'change did not request unknown');
   const empty=await t.innerText();
   assert(empty.trim()&&!empty.includes('#done')&&empty!==initial&&/filtr|interromp|desconhec|status/i.test(empty),'missing filtered empty message');
   await s.selectOption('failed');await p.waitForTimeout(100);await s.selectOption('done');
   await p.waitForTimeout(750);
   assert(calls.includes('failed')&&calls.includes('done'),'missing filter requests');
   assert((await t.innerText()).includes('#done')&&!(await t.innerText()).includes('#failed'),'stale response overwrote current filter');
   const n=calls.length;
   await p.click('#refresh');await p.waitForTimeout(650);
   assert(calls.length>n&&calls.at(-1)==='done'&&await s.inputValue()==='done','refresh lost filter');
  }
  assert(!errors.length,errors[0]);
  console.log('Edge OK '+width+(filter?' filtro':''));
 } catch(e){throw Error(width+' '+(errors[0]||e.message.split('\n')[0]));}
 finally{await ctx.close()}
}
(async()=>{
 for(const m of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)){
  new vm.Script(m[1],{filename:'dashboard.html',lineOffset:html.slice(0,m.index).split('\n').length-1});
 }
 const b=await chromium.launch({channel:'msedge',headless:true,args:['--disable-background-networking','--proxy-server=http://127.0.0.1:1','--host-resolver-rules=MAP * ~NOTFOUND']});
 try{for(const w of [1440,390])await check(b,w)}finally{await b.close()}
})().catch(e=>{console.error(e.stack.split('\n')[0],e.message.slice(0,150));process.exitCode=1});
