// Real isolated Core materializer, owner review receipt, Yjs and Client.
import assert from 'node:assert/strict'
import { mkdir, writeFile } from 'node:fs/promises'
import http from 'node:http'
import net from 'node:net'
import path from 'node:path'
import { chromium } from '@playwright/test'
const app = new URL(process.env.ADAOS_CW_PREVIEW_APP_URL || 'http://127.0.0.1:9989/')
const core = new URL(process.env.ADAOS_CW_PREVIEW_CORE_URL || 'http://127.0.0.1:9990/')
const runtime = new URL(process.env.ADAOS_CW_PREVIEW_RUNTIME_AUTHORITY || 'http://127.0.0.1:8778/')
for (const url of [app,core,runtime]) assert.equal(url.hostname,'127.0.0.1','Use only the isolated loopback stand')
assert.ok(!['8777','8778','3030'].includes(core.port),'Do not use the developer runtime')
assert.ok(!['8777','8778','3030'].includes(app.port),'Do not use the developer Client')
assert.ok(['8777','8778'].includes(runtime.port),'Use a supported logical Client runtime authority')
const output=process.env.ADAOS_CW_PREVIEW_OUTPUT
if(!output)throw new Error('Set ADAOS_CW_PREVIEW_OUTPUT to a unique e2e/artifacts directory')
await mkdir(output,{recursive:true})
// Client local discovery intentionally admits only its two normal runtime
// slots. Route that logical authority exclusively to this stand, without
// binding either actual developer-runtime port or changing Client admission.
// This private test proxy is not a general forward proxy: the complete set of
// destinations is the two expressly supplied isolated process endpoints.
const routes=new Map([[runtime.host,core],[app.host,app]])
const proxyReads=[],sockets=new Set()
const targetFor=value=>{
  try{const logical=new URL(value);return ['http:','ws:'].includes(logical.protocol)&&!logical.username&&!logical.password?routes.get(logical.host):undefined}catch{return undefined}
}
const proxy=http.createServer((req,res)=>{
  const target=targetFor(req.url)
  if(!target){res.writeHead(403);return res.end()}
  const url=new URL(req.url),headers={...req.headers}
  delete headers['proxy-connection'];delete headers['proxy-authorization']
  proxyReads.push({authority:url.host,path:url.pathname,method:req.method})
  const upstream=http.request({hostname:target.hostname,port:target.port,path:url.pathname+url.search,method:req.method,headers},reply=>{
    res.writeHead(reply.statusCode,reply.headers);reply.pipe(res)
  })
  upstream.on('error',()=>{if(!res.headersSent)res.writeHead(502);res.end()})
  req.pipe(upstream)
})
proxy.on('connection',socket=>{sockets.add(socket);socket.on('close',()=>sockets.delete(socket))})
const bridge=(socket,target,onConnect)=>{
  const upstream=net.createConnection({host:target.hostname,port:Number(target.port)},()=>onConnect(upstream))
  sockets.add(upstream);upstream.on('close',()=>{sockets.delete(upstream);socket.destroy()})
  upstream.on('error',()=>socket.destroy());socket.on('error',()=>upstream.destroy());socket.on('close',()=>upstream.destroy())
  socket.pipe(upstream);upstream.pipe(socket)
}
proxy.on('connect',(req,socket,head)=>{
  const target=targetFor('http://'+req.url)
  if(!target)return socket.end('HTTP/1.1 403 Forbidden\r\n\r\n')
  proxyReads.push({authority:req.url,method:'CONNECT'})
  bridge(socket,target,upstream=>{socket.write('HTTP/1.1 200 Connection Established\r\n\r\n');if(head.length)upstream.write(head)})
})
proxy.on('upgrade',(req,socket,head)=>{
  const target=targetFor(req.url)
  if(!target)return socket.end('HTTP/1.1 403 Forbidden\r\n\r\n')
  const url=new URL(req.url);proxyReads.push({authority:url.host,path:url.pathname,method:'UPGRADE'})
  bridge(socket,target,upstream=>{
    upstream.write(`${req.method} ${url.pathname}${url.search} HTTP/${req.httpVersion}\r\n`+
      req.rawHeaders.reduce((out,value,index,all)=>index%2?out:out+`${value}: ${all[index+1]}\r\n`,'')+'\r\n')
    if(head.length)upstream.write(head)
  })
})
await new Promise(resolve=>proxy.listen(0,'127.0.0.1',resolve))
let browser
try{browser=await chromium.launch({headless:true,proxy:{server:`http://127.0.0.1:${proxy.address().port}`},args:['--proxy-bypass-list=<-loopback>'],
...(process.env.ADAOS_CHROME_PATH?{executablePath:process.env.ADAOS_CHROME_PATH}:{channel:'chrome'})})}
catch(error){proxy.close();throw error}
const checks=[],errors=[],consoleEvents=[]
const api=async(route,method='GET')=>{
  const response=await fetch(new URL(route,core),{method,headers:{'X-AdaOS-Token':'fixture-workspace-preview'}})
  assert.equal(response.status,200,route);return response.json()
}
const snapshot=page=>page.evaluate(()=>{
  const a=window.ng?.getComponent(document.querySelector('app-root')),y=a?.ydoc,m=y?.getRenderMaterializationSnapshot?.(),sync=y?.getSyncRuntimeSnapshot?.()
  return {webspace:y?.getWebspaceId?.(),scenario:m?.currentScenario,revision:m?.materializationRevision,fingerprint:m?.sourceFingerprint,
    ready:m?.ready,previewStatus:y?.getWorkspacePreviewFrameStatus?.(),preferred:y?.getPreferredWebspaceId?.(),
    sync:sync&&{state:sync.connectionState,providerSynced:sync.providerSynced,providerLive:sync.providerLive,initFailure:sync.lastInitFailureReason,missing:m?.missingBranches}}
})
let active
async function open(width,height){
  const context=await browser.newContext({viewport:{width,height}})
  const allowed=new Set([app.origin,runtime.origin])
  await context.route(target=>!allowed.has(target.origin)&&!['data:','blob:'].includes(target.protocol),route=>route.abort())
  await context.addInitScript(({coreUrl})=>{
    window.__ADAOS_BASE__=coreUrl;window.__ADAOS_FIXED_RUNTIME_BASE__=coreUrl;window.__ADAOS_DEBUG__=true
    if(window.parent===window){
      const values={adaos_hub_base:coreUrl,adaos_local_hub_base:coreUrl,adaos_try_local_hub:'1',adaos_hub_token:'fixture-workspace-preview',
        adaos_local_subnet_id:'cw-preview-subnet',adaos_selected_zone:'lo',adaos_last_used_zone:'lo',adaos_device_id:'cw-preview-browser',adaos_webspace_id:'desktop'}
      for(const [key,value] of Object.entries(values))localStorage.setItem(key,value)
    }
  },{coreUrl:runtime.origin})
  const page=await context.newPage();active={context,page}
  page.on('pageerror',error=>errors.push(String(error.message).slice(0,500)))
  page.on('console',msg=>{if(['error','warning'].includes(msg.type()))consoleEvents.push(msg.text().slice(0,350))})
  page.on('requestfailed',req=>{if([app.origin,runtime.origin].some(x=>req.url().startsWith(x)))consoleEvents.push(req.failure()?.errorText+' '+new URL(req.url()).pathname)})
  page.on('response',res=>{if(res.status()>=400&&res.url().startsWith(runtime.origin))consoleEvents.push(res.status()+' '+new URL(res.url()).pathname)})
  // Prove the virtual authority reaches the intended isolated owner before
  // allowing the actual Client to make any requests in this context.
  const count=proxyReads.length
  const probe=await page.goto(new URL('/api/ping?realtime_ingress=1',runtime).href,{timeout:15000})
  assert.equal((await probe.json()).subnet_id,'cw-preview-subnet')
  assert.ok(proxyReads.slice(count).some(row=>row.authority===runtime.host&&row.path==='/api/ping'),'Browser must use the isolated proxy')
  const url=new URL(app);for(const [key,value] of Object.entries({zone:'lo',webspace_id:'desktop',scenario_id:'cw_preview_host',debug:'1'}))url.searchParams.set(key,value)
  await page.goto(url.href,{waitUntil:'domcontentloaded',timeout:60000})
  const panel=page.locator('[data-webui-widget-id="host-preview"]')
  await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
  const iframe=panel.locator('iframe');await iframe.waitFor({state:'visible',timeout:5000})
  const child=await (await iframe.elementHandle()).contentFrame()
  await child.locator('[data-webui-widget-id="editions-inspection"]').waitFor({timeout:30000})
  const parentBefore=await snapshot(page),childBefore=await snapshot(child)
  assert.equal(parentBefore.webspace,'desktop');assert.equal(parentBefore.preferred,'desktop')
  assert.equal(childBefore.webspace,'desktop-dev');assert.equal(childBefore.scenario,'builder_reference')
  assert.equal(childBefore.revision,'002');assert.equal(childBefore.previewStatus,'ready');assert.equal(childBefore.preferred,'desktop')
  const exact=(await api('/fixture/receipts')).receipts.at(-1).observed.destination
  assert.equal(childBefore.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
  const dimensions=await panel.evaluate(el=>({width:el.getBoundingClientRect().width,document:document.documentElement.scrollWidth,view:innerWidth}))
  assert.ok(dimensions.document<=dimensions.view+2,'Preview must not widen the desktop')
  await child.locator('[data-focus-ref="artifact-old-r1"]').first().click({timeout:15000})
  await child.locator('[data-webui-widget-id="editions-inspection"]').getByText('revision:old-r1',{exact:false}).waitFor({timeout:8000})
  assert.equal((await snapshot(page)).webspace,'desktop');assert.equal((await snapshot(child)).revision,'002')
  await page.screenshot({path:path.join(output,`${width}-inline.png`),animations:'disabled'})
  checks.push({check:'live_exact_interactive_preview',width,parent:parentBefore,child:childBefore,owner:exact,dimensions})
  console.log(JSON.stringify({check:'live_exact_interactive_preview',width,revision:childBefore.revision}))
  return {context,page,panel,iframe,child}
}
try{
  const wide=await open(1440,960)
  await api('/fixture/revision/003','POST')
  await wide.panel.locator('[data-preview-status="stale"], [data-preview-status="unavailable"]').waitFor({timeout:45000})
  await wide.iframe.waitFor({state:'hidden',timeout:10000})
  assert.equal(await wide.child.locator('[data-webui-widget-id="different-revision-only"]').count(),0)
  assert.equal((await snapshot(wide.page)).webspace,'desktop')
  const old=await api('/fixture/receipts');assert.equal(old.preview_target.revision,'003');assert.equal(old.source_home,'cw_preview_host')
  await wide.page.screenshot({path:path.join(output,'1440-stale.png'),animations:'disabled'})
  await wide.panel.getByRole('button',{name:'Retry Preview'}).click({timeout:6000})
  await wide.panel.locator('[data-preview-status="unavailable"], [data-preview-status="denied"]').waitFor({timeout:30000})
  checks.push({check:'independent_revision_drift_and_denied_reopen',owner:old.preview_target,sourceHome:old.source_home})
  await wide.context.close();active=undefined
  await api('/fixture/revision/002?advertise=true','POST')
  const compact=await open(390,844)
  await compact.context.close();active=undefined
  await writeFile(path.join(output,'receipt.json'),JSON.stringify({ok:true,checks,errors,routing:{logical:runtime.origin,isolated:core.origin,observations:proxyReads.filter(row=>row.authority===runtime.host).slice(-60)}},null,2))
  console.log(JSON.stringify({ok:true,checks:checks.length,pageErrors:errors.length}))
}catch(error){
  let diagnostic={}
  if(active){try{
    diagnostic={parent:await snapshot(active.page),pageText:(await active.page.locator('body').innerText()).slice(0,3500),
      frames:await Promise.all(active.page.frames().map(async frame=>({url:frame.url(),state:await snapshot(frame).catch(()=>null)})))}
    await active.page.screenshot({path:path.join(output,'failed.png'),animations:'disabled'})
  }catch{}}
  await writeFile(path.join(output,'receipt.json'),JSON.stringify({ok:false,checks,errors,consoleEvents:consoleEvents.slice(-60),diagnostic,error:String(error),routing:proxyReads.filter(row=>row.authority===runtime.host).slice(-60)},null,2))
  throw error
}finally{await browser.close();for(const socket of sockets)socket.destroy();proxy.close()}
