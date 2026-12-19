'use strict';
// No paths, content or account data are emitted in the public Python result.
const fs = require('node:fs');
const path = require('node:path');
const root = path.resolve(process.env.LOCALAPPDATA, 'hermes/tools/ui-check/node_modules/playwright-core');
const {chromium} = require(root);
const origin = 'https://painel-visual.invalid/';
const fixture = {
  github:{login:'demo',repo:'demo/projeto',permission:'READ'},
  loginFlow:{state:'idle',code:null,message:null},
  ollama:{online:true,models:[
    {name:'qwen3.5:9b-hermes-fast',context:65536,vramMB:6700},
    {name:'gemma4:12b-worker-local',context:32768,vramMB:8300},
  ]},
  gpu:{usedMB:19000,totalMB:24576,name:'RTX 3090'},
  orca:{online:true,agents:[{name:'hermes',state:'working'},{name:'opencode',state:'done'}]},
  hermes:{online:true}
};
const csp = "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; " +
  "img-src data: blob:; font-src data:; connect-src 'self'; form-action 'none'; frame-src 'none'; base-uri 'none'";

async function capture(browser, html, width, height) {
  const mobile = width === 390;
  const ctx = await browser.newContext({
    viewport:{width,height}, offline:true, isMobile:mobile, hasTouch:mobile,
    deviceScaleFactor:1, serviceWorkers:'block', acceptDownloads:false, locale:'pt-BR'
  });
  try {
    let served = false, jsErrors = 0, blocked = 0, simulated = 0;
    await ctx.route('**/*', route => {
      const req = route.request();
      if (!served && req.isNavigationRequest() && req.url() === origin) {
        served = true;
        return route.fulfill({body:html,contentType:'text/html; charset=utf-8',
          headers:{'Content-Security-Policy':csp}});
      }
      if (req.method() === 'GET' && req.url() === origin + 'api/status') {
        simulated++;
        return route.fulfill({json:fixture});
      }
      if (req.method()==='POST' && req.url()===origin+'api/control'
          && req.postDataJSON().action==='overview') {
        simulated++;
        return route.fulfill({json:{
          projects:['demo'], installed:fixture.ollama.models.map(m=>m.name),
          metrics:{cpu:23,ram:{usedMB:18000,totalMB:40960},gpu:34,wsl:{usedMB:5100,totalMB:12288},quotas:[],mode:'manager'},
          usage:{counts:{local:0,free:0,paid:0},recent:[],input:0,output:0}
        }});
      }
      blocked++;
      return route.abort('blockedbyclient');
    });
    await ctx.routeWebSocket('**/*', socket => { blocked++; return socket.close(); });
    const page = await ctx.newPage();
    page.setDefaultTimeout(10000);
    page.on('pageerror',()=>jsErrors++);
    await page.goto(origin,{waitUntil:'load'});
    await page.waitForTimeout(650);
    const metrics = await page.evaluate(() => {
      const doc = document.documentElement;
      const width = doc.clientWidth;
      const overflow = Math.max(0, doc.scrollWidth-width);
      const offscreen = [...document.querySelectorAll('button,a,input,textarea,select')].filter(node=>{
        const r = node.getBoundingClientRect();
        return r.width>0 && (r.left < -1 || r.right > width+1);
      }).length;
      // Never copy free text, aria labels with account names or form values into
      // the evidence. Only allow known static product labels in the viewport.
      const safeLabels = new Set([
        'Visão geral','Agentes','Modelos','Projetos','Uso','Conversar','Ver todos',
        'Ver agentes','Atualizar dados','Preferências','Memória de vídeo','Serviços',
        'Modelos carregados','Cotas dos agentes','Sessões do Orca','Repasses do Orca',
        'Distribuição de tarefas','Execuções do gestor','Fila do painel','Carregamento local',
        'Projeto de trabalho','Revisão de código','Analisar imagem','Nova conversa'
      ]);
      function visible(node) {
        const r = node.getBoundingClientRect();
        if (!r.width || !r.height || !node.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}))
          return false;
        const x = r.left + r.width/2, y = r.top + r.height/2;
        return x>=0 && x<width && y>=0 && y<innerHeight && node.contains(document.elementFromPoint(x,y));
      }
      function labels(nodes) {
        const found = new Set();
        for (const n of nodes.filter(visible)) {
          const label = n.id==='authBtn' ? 'GitHub' :
            [n.innerText, n.getAttribute('aria-label')].map(v=>(v||'').trim())
              .find(v=>safeLabels.has(v));
          if (label) found.add(label);
        }
        return [...found].slice(0,16);
      }
      const nav = [...document.querySelectorAll('nav,[role=navigation]')].find(n=>
        [...n.querySelectorAll('button,a')].some(visible));
      let navigation = null;
      if (nav) {
        const r = nav.getBoundingClientRect();
        const horizontal = r.width >= r.height;
        const position = horizontal ?
          (r.bottom <= innerHeight/3 ? 'topo' : r.top >= innerHeight*2/3 ? 'rodapé' : 'centro') :
          (r.right <= width/2 ? 'esquerda' : r.left >= width/2 ? 'direita' : 'centro');
        navigation = {
          position,orientation:horizontal?'horizontal':'vertical',
          bounds_xywh:[r.x,r.y,r.width,r.height].map(Math.round),
          labels:labels([...nav.querySelectorAll('button,a')])
        };
      }
      const evidence = {
        navigation,
        headings:labels([...document.querySelectorAll('h1,h2')]),
        controls:labels([...document.querySelectorAll('button,a')].filter(n=>!nav?.contains(n)))
      };
      return {layout_width:width,overflow_px:overflow,offscreen_controls:offscreen,
        viewport_meta:!!document.querySelector('meta[name="viewport"]'),evidence};
    });
    const jpeg = await page.screenshot({type:'jpeg',quality:90,animations:'disabled',fullPage:false});
    const layout_pass = !jsErrors && !metrics.overflow_px && !metrics.offscreen_controls &&
      (!mobile || (metrics.viewport_meta && metrics.layout_width===width));
    return {width,height,...metrics,js_errors:jsErrors,blocked_requests:blocked,
      simulated_requests:simulated,layout_pass,jpeg:jpeg.toString('base64')};
  } finally { await ctx.close(); }
}

(async()=>{
  const html = fs.readFileSync(0,'utf8');
  const browser = await chromium.launch({channel:'msedge',headless:true,args:[
    '--disable-background-networking','--disable-sync','--disable-component-update',
    '--disable-extensions','--no-pings','--disable-quic','--dns-prefetch-disable',
    '--host-resolver-rules=MAP * ~NOTFOUND','--proxy-server=http://127.0.0.1:1'
  ]});
  try {
    const shots = [await capture(browser,html,1440,900),await capture(browser,html,390,844)];
    process.stdout.write(JSON.stringify(shots));
  } finally { await browser.close(); }
})().catch(()=>{process.exitCode=1;});
