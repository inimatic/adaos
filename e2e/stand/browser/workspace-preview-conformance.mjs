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
const installed = process.env.ADAOS_CW_BUILDER_DELIVERY === '1'
const activityAdoption = process.env.ADAOS_CW_ACTIVITY_ADOPTION === '1'
const activityCopyAdoption = process.env.ADAOS_CW_ACTIVITY_COPY_ADOPTION === '1'
const geometryAdoption = process.env.ADAOS_CW_GEOMETRY_ADOPTION === '1'
const geometryTicket = process.env.ADAOS_CW_GEOMETRY_TICKET_WITNESS === '1'
const coldPreview = process.env.ADAOS_CW_COLD_PREVIEW === '1'
const contentAdoption = process.env.ADAOS_CW_ACTIVITY_CONTENT_ADOPTION === '1'
const decisionAdoption = process.env.ADAOS_CW_ACTIVITY_DECISION_ADOPTION === '1'
const recoveryAdoption = process.env.ADAOS_CW_ACTIVITY_RECOVERY_ADOPTION === '1'
const activityNative = process.env.ADAOS_CW_ACTIVITY_NATIVE === '1'
const activityNativeCopy = process.env.ADAOS_CW_ACTIVITY_NATIVE_COPY === '1'
const activityNativeProposed = process.env.ADAOS_CW_ACTIVITY_NATIVE_PROPOSED === '1'
const resumeInstalled = process.env.ADAOS_CW_BUILDER_DELIVERY_RESUME === '1'
const installedNative = process.env.ADAOS_CW_INSTALLED_NATIVE === '1'
const automationRetry = process.env.ADAOS_CW_AUTOMATION_RETRY === '1'
const activityWorkerWitness = process.env.ADAOS_CW_ACTIVITY_WORKER_WITNESS === '1'
const nativeCase = process.env.ADAOS_CW_NATIVE_CASE || ''
const authorityNative = process.env.ADAOS_CW_NATIVE_AUTHORITY === '1'
const structuralNative = process.env.ADAOS_CW_NATIVE_STRUCTURAL === '1'
const studioNative = process.env.ADAOS_CW_NATIVE_STUDIO === '1'
const activityLayoutExperiment = process.env.ADAOS_CW_ACTIVITY_LAYOUT_EXPERIMENT === '1'
const activityLayoutInstalled = process.env.ADAOS_CW_ACTIVITY_LAYOUT_INSTALLED === '1'
const decisionWitness = process.env.ADAOS_CW_DECISION_WITNESS === '1'
const nativeOptionReview = process.env.ADAOS_CW_NATIVE_OPTION_REVIEW === '1'
const installedEvolution = process.env.ADAOS_CW_INSTALLED_NATIVE_EVOLUTION === '1'
const installedReversal = process.env.ADAOS_CW_INSTALLED_NATIVE_REVERSAL === '1'
const installedCopySuggestion = process.env.ADAOS_CW_INSTALLED_NATIVE_COPY_SUGGESTION === '1'
const installedCopyRefinement = process.env.ADAOS_CW_INSTALLED_NATIVE_COPY_REFINEMENT === '1'
const installedActivityOrder = process.env.ADAOS_CW_INSTALLED_NATIVE_ACTIVITY_ORDER === '1'
const installedActivityOrderSuggestion = process.env.ADAOS_CW_INSTALLED_NATIVE_ACTIVITY_ORDER_SUGGESTION === '1'
const installedActivityOrderRefinement = process.env.ADAOS_CW_INSTALLED_NATIVE_ACTIVITY_ORDER_REFINEMENT === '1'
const installedActivityAdvice = process.env.ADAOS_CW_INSTALLED_NATIVE_ACTIVITY_ADVICE_SUGGESTION === '1'
const installedActivityAdviceCoach = process.env.ADAOS_CW_INSTALLED_NATIVE_ACTIVITY_ADVICE_COACH === '1'
const installedModelReview = process.env.ADAOS_CW_INSTALLED_NATIVE_MODEL_REVIEW === '1'
const reviewEvidenceWitness = process.env.ADAOS_CW_OPTION_REVIEW_EVIDENCE === '1'
const decisionOnly = process.env.ADAOS_CW_DECISION_ONLY === '1'
const boundDecision = process.env.ADAOS_CW_BOUND_DECISION === '1'
const boundPreview = process.env.ADAOS_CW_BOUND_PREVIEW === '1'
const pmRehearsal = process.env.ADAOS_CW_PM_REHEARSAL === '1'
const pmInteractive = process.env.ADAOS_CW_PM_INTERACTIVE === '1'
const advisoryCase = process.env.ADAOS_CW_ADVISORY_REFERENCE || ''
const untitledStructuralGroup = process.env.ADAOS_CW_UNTITLED_STRUCTURAL_GROUP === '1'
const nativeResourceCase=['loan_returns','loan_returns_context'].includes(nativeCase)
const nativeOrdinaryCase=nativeCase==='independent_directories'
assert.ok(['','builder','pm','museum','workshop','builder_content','builder_fields','loan_returns','loan_returns_context','independent_directories'].includes(nativeCase))
assert.ok(!structuralNative||(authorityNative&&nativeCase==='pm'))
assert.ok(!studioNative||(authorityNative&&['builder','pm'].includes(nativeCase)&&!structuralNative))
assert.ok(!activityLayoutExperiment||(authorityNative&&activityNativeProposed&&nativeCase==='builder_fields'&&!studioNative))
assert.ok(!activityLayoutInstalled||(activityLayoutExperiment&&installed&&!activityAdoption))
assert.ok(!installedNative||(!installed&&['builder','pm'].includes(nativeCase)))
assert.ok(!activityWorkerWitness||automationRetry)
assert.ok(!nativeOptionReview||(decisionWitness&&nativeCase==='pm'&&!installed&&!boundDecision))
assert.ok(!pmRehearsal || (boundDecision && boundPreview))
assert.ok(!pmInteractive || pmRehearsal)
const pmEvolution=installedActivityOrder||installedActivityAdvice
assert.ok(!installedEvolution||(installed&&nativeCase===(pmEvolution?'pm':'independent_directories')&&authorityNative&&!installedNative&&!decisionWitness))
assert.ok(!installedActivityOrder||installedEvolution)
assert.ok(!installedActivityOrderSuggestion||installedActivityOrder)
assert.ok(!installedActivityOrderRefinement||installedActivityOrderSuggestion)
assert.ok(!installedActivityAdvice||(installedEvolution&&!installedActivityOrder))
assert.ok(!installedActivityAdviceCoach||installedActivityAdvice)
assert.ok(!installedReversal||(installedEvolution&&!pmEvolution))
assert.ok(!installedCopySuggestion||(installedEvolution&&!installedReversal&&!pmEvolution))
assert.ok(!installedCopyRefinement||installedCopySuggestion)
assert.ok(!installedModelReview||(installed&&nativeCase==='pm'&&authorityNative&&!installedNative&&!decisionWitness&&!installedEvolution))
assert.ok(!reviewEvidenceWitness||nativeOptionReview)
assert.ok(!activityAdoption||(installed&&!nativeCase&&!installedNative&&!automationRetry&&!decisionWitness))
assert.ok(!activityCopyAdoption || activityAdoption)
assert.ok(!geometryAdoption || activityCopyAdoption)
assert.ok(!contentAdoption || geometryAdoption)
assert.ok(!geometryTicket || contentAdoption)
assert.ok(!coldPreview || (contentAdoption&&!geometryTicket))
assert.ok(!decisionAdoption || contentAdoption)
assert.ok(!recoveryAdoption || decisionAdoption)
assert.ok(!activityNative||((!installed||activityLayoutInstalled)&&!installedNative&&!decisionWitness&&['builder','pm','workshop','builder_content','builder_fields','loan_returns','loan_returns_context','independent_directories'].includes(nativeCase)
  &&(!authorityNative||activityNativeProposed&&(nativeCase==='builder_fields'||nativeResourceCase||nativeOrdinaryCase))))
assert.ok(!activityNativeCopy||(activityNative&&nativeCase==='builder'))
assert.ok(!activityNativeProposed||(activityNative&&!activityNativeCopy&&['builder','pm','workshop','builder_content','builder_fields','loan_returns','loan_returns_context','independent_directories'].includes(nativeCase)))
assert.ok(!['workshop','builder_content','builder_fields','loan_returns','loan_returns_context','independent_directories'].includes(nativeCase)||activityNativeProposed||installedEvolution)
assert.ok(!(nativeResourceCase||nativeOrdinaryCase)||authorityNative)
assert.ok(['','builder','pm','required_notice'].includes(advisoryCase))
assert.ok(!advisoryCase||(!nativeCase&&!installed&&!installedNative&&!decisionWitness&&!automationRetry))
assert.ok(!untitledStructuralGroup||advisoryCase==='pm')
const hostScenario = installed||installedNative||automationRetry?'builder':boundDecision?'pm_reference':'cw_preview_host'
const previewWidget = installed||installedNative?'design-preview-inline':'host-preview'
const targetScenario = nativeCase?'cw_native_'+nativeCase:advisoryCase?'cw_advice_'+advisoryCase:'builder_reference'
const nativeSpecs={
  builder:{surface:'editions',current:'artifact-work-r2',other:'artifact-old-r1',unavailable:'artifact-future-r3',
    currentRef:'revision:work-r2',otherRef:'revision:old-r1',task:'operation-work-r2'},
  pm:{surface:'executors',current:'executor-app',other:'executor-site',unavailable:'executor-video',
    currentRef:'application:demo/rev-9',otherRef:'site:landing/rev-12',task:'operation-build-9'},
  museum:{surface:'exhibits',current:'gallery-plan',other:'light-test',unavailable:'audio-guide',
    currentRef:'gallery:layout/r3',otherRef:'lighting:test/r4',task:'mounting-17'},
}
const spec=nativeSpecs[nativeCase||'builder']||nativeSpecs.builder
const {surface,current:currentSelection,other:otherSelection,unavailable:unavailableSelection,
       currentRef:currentReference,otherRef:otherReference}=spec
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
proxy.on('connection',socket=>{sockets.add(socket);socket.on('error',()=>socket.destroy());socket.on('close',()=>sockets.delete(socket))})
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
try{browser=await chromium.launch({headless:!pmInteractive,proxy:{server:`http://127.0.0.1:${proxy.address().port}`},args:['--proxy-bypass-list=<-loopback>'],
...(process.env.ADAOS_CHROME_PATH?{executablePath:process.env.ADAOS_CHROME_PATH}:{channel:'chrome'})})}
catch(error){proxy.close();throw error}
const checks=[],errors=[],consoleEvents=[]
const api=async(route,method='GET',body)=>{
  const response=await fetch(new URL(route,core),{method,headers:{'X-AdaOS-Token':'fixture-workspace-preview',...(body?{'Content-Type':'application/json'}:{})},
    ...(body?{body:JSON.stringify(body)}:{})})
  const payload=await response.json();assert.equal(response.status,200,route+' '+JSON.stringify(payload).slice(0,1000));return payload
}
const toolRead=async(name,arguments_)=>{
  const response=await fetch(new URL('/api/tools/call',core),{method:'POST',headers:{'X-AdaOS-Token':'fixture-workspace-preview','Content-Type':'application/json'},
    body:JSON.stringify({tool:name,arguments:arguments_,context:{webspace_id:'desktop',current_scenario:'builder'},intent:'read',dev:false})})
  const payload=await response.json();assert.equal(response.status,200,JSON.stringify(payload).slice(0,1500))
  return payload.result??payload
}
const snapshot=page=>page.evaluate(()=>{
  const a=window.ng?.getComponent(document.querySelector('app-root')),y=a?.ydoc,m=y?.getRenderMaterializationSnapshot?.(),sync=y?.getSyncRuntimeSnapshot?.()
  const schema=y?.toJSON?.(y?.getPath?.('ui/application/desktop/pageSchema'))
  return {webspace:y?.getWebspaceId?.(),scenario:m?.currentScenario,revision:m?.materializationRevision,fingerprint:m?.sourceFingerprint,
    ready:m?.ready,previewStatus:y?.getWorkspacePreviewFrameStatus?.(),preferred:y?.getPreferredWebspaceId?.(),
    layout:schema?.layout?.pattern,compactPeers:schema?.layout?.compactPeers,
    peerSource:schema?.layout?.regions?.filter(x=>schema?.layout?.compactPeers?.regionIds?.includes(x.id)),
    selection:y?.toJSON?.(y?.getPath?.('data/builder/selection'))?.object_id,
    workspaces:[...document.querySelectorAll('ada-workspace-layout')].map(el=>{
      const widget=window.ng?.getComponent(el)
      return {compact:widget?.compact,bodyRegions:widget?.bodyAreas?.map(x=>x.id),peerRegions:widget?.peerAreas?.map(x=>x.id),
        variant:widget?.plan?.variantId,peers:widget?.plan?.compactPeers,
        areas:widget?.plan?.areas?.map(({id,role,label,label_i18n,presentation,size})=>({id,role,label,label_i18n,presentation,size})),width:el.clientWidth}
    }),
    sync:sync&&{state:sync.connectionState,providerSynced:sync.providerSynced,providerLive:sync.providerLive,initFailure:sync.lastInitFailureReason,missing:m?.missingBranches}}
})
let active
async function openPage(width,height,options={}){
  if(options.lang||options.theme){
    // The authenticated profile, not a browser's first-paint hint, owns the
    // language/theme. Change only the isolated test actor via the normal API.
    const before=(await api('/api/personalization/current-user/header-settings')).settings
    assert.equal(before.user_id,'cw-preview-owner')
    const response=await fetch(new URL('/api/personalization/current-user/settings',core),{
      method:'PATCH',headers:{'X-AdaOS-Token':'fixture-workspace-preview','Content-Type':'application/json'},
      body:JSON.stringify({profile:{language:options.lang,locale:options.lang==='ru'?'ru-RU':'en-US'},
        preferences:{theme:options.theme||'system'}})
    })
    assert.equal(response.status,200)
    const {settings}=await response.json()
    assert.equal(settings.user_id,before.user_id);assert.equal(settings.language,options.lang)
  }
  const context=await browser.newContext({viewport:{width,height},colorScheme:options.theme||'light',locale:options.lang==='ru'?'ru-RU':'en-US'})
  const allowed=new Set([app.origin,runtime.origin])
  await context.route(target=>!allowed.has(target.origin)&&!['data:','blob:'].includes(target.protocol),route=>route.abort())
  await context.addInitScript(({coreUrl,lang})=>{
    window.__ADAOS_BASE__=coreUrl;window.__ADAOS_FIXED_RUNTIME_BASE__=coreUrl;window.__ADAOS_DEBUG__=true
    if(window.parent===window){
      const values={adaos_hub_base:coreUrl,adaos_local_hub_base:coreUrl,adaos_try_local_hub:'1',adaos_hub_token:'fixture-workspace-preview',
        adaos_local_subnet_id:'cw-preview-subnet',adaos_selected_zone:'lo',adaos_last_used_zone:'lo',adaos_device_id:'cw-preview-browser',adaos_webspace_id:'desktop',adaos_lang:lang}
      for(const [key,value] of Object.entries(values))localStorage.setItem(key,value)
    }
  },{coreUrl:runtime.origin,lang:options.lang||'en'})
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
  const url=new URL(app);for(const [key,value] of Object.entries({zone:'lo',webspace_id:'desktop',scenario_id:hostScenario,debug:'1'}))url.searchParams.set(key,value)
  await page.goto(url.href,{waitUntil:'domcontentloaded',timeout:60000})
  return {context,page}
}
async function open(width,height,revision='002',options={}){
  const {context,page}=await openPage(width,height,options)
  const panel=page.locator(`[data-webui-widget-id="${previewWidget}"]`)
  await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
  const iframe=panel.locator('iframe');await iframe.waitFor({state:'visible',timeout:5000})
  const child=await (await iframe.elementHandle()).contentFrame()
  // At 390px the installed host also has its own persistent command/status
  // bands. Use the generic same-frame expansion for actual nested inspection,
  // rather than pretend an off-screen inner pointer is visible above them.
  // The child context and its exact owner address must not change.
  let expandedInstalled=false
  if((installed||installedNative)&&width<=390){
    const original=await iframe.getAttribute('src')
    await panel.locator('button.expand').click({timeout:15000})
    await page.waitForFunction(()=>document.fullscreenElement?.classList.contains('preview'),null,{timeout:12000})
    assert.equal(await iframe.getAttribute('src'),original)
    expandedInstalled=true
  }
  const detail=child.locator(`[data-webui-widget-id="${surface}-inspection"]`)
  await detail.waitFor({timeout:30000})
  const parentBefore=await snapshot(page),childBefore=await snapshot(child)
  assert.equal(parentBefore.webspace,'desktop');assert.equal(parentBefore.preferred,'desktop')
  assert.equal(childBefore.webspace,'desktop-dev');assert.equal(childBefore.scenario,targetScenario)
  assert.equal(childBefore.revision,revision);assert.equal(childBefore.previewStatus,'ready');assert.equal(childBefore.preferred,'desktop')
  const ownerReceipt=await api(installedNative?'/fixture/native-authoring/'+nativeCase:'/fixture/receipts')
  const exact=installedNative?ownerReceipt.preview.destination:ownerReceipt.receipts.at(-1).observed.destination
  if(installedNative){
    assert.equal(ownerReceipt.status,'published_prototype')
    assert.equal(ownerReceipt.artifact.revision,revision)
    assert.equal(ownerReceipt.artifact.project_ref,'scenario:'+targetScenario)
    assert.equal(ownerReceipt.preview.status,'ready')
    assert.equal(ownerReceipt.execution_adapter,'personal_chatgpt_prototype.v1')
  }else if(authorityNative&&!revision.startsWith('EXP-')){
    assert.equal(ownerReceipt.authority_publication.materialized_ui_digest,exact.expected_ui_digest)
    assert.equal(ownerReceipt.authority_publication.revision,revision)
    assert.equal(ownerReceipt.authority_publication.project_ref,'scenario:'+targetScenario)
  }else if(studioNative&&revision.startsWith('EXP-')){
    assert.equal(ownerReceipt.studio_revision.revision,revision)
    assert.equal(ownerReceipt.studio_revision.materialized_ui_digest,exact.expected_ui_digest)
    assert.equal(ownerReceipt.studio_revision.authored_unchanged,true)
  }
  assert.equal(childBefore.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
  const dimensions=await panel.evaluate(el=>({width:el.getBoundingClientRect().width,document:document.documentElement.scrollWidth,view:innerWidth}))
  assert.ok(dimensions.document<=dimensions.view+2,'Preview must not widen the desktop')
  const row=id=>child.locator(`[data-focus-ref="${id}"]`).first()
  if(nativeCase){
    const initial=revision==='001'||structuralNative||studioNative||installedNative?currentSelection:otherSelection
    const initialRef=revision==='001'||structuralNative||studioNative||installedNative?currentReference:otherReference
    await detail.getByText(initialRef,{exact:true}).waitFor({timeout:10000})
    assert.equal(await row(initial).getAttribute('aria-pressed'),'true')
    assert.equal(await row(currentSelection).getAttribute('aria-current'),'step')
    assert.ok(await row(unavailableSelection).isDisabled() || await row(unavailableSelection).getAttribute('aria-disabled')==='true',
      'Unavailable exact record must not be selectable')
    // The newly generated nonready nested Preview must not invent an iframe.
    if(nativeCase!=='museum'){
      const nested=child.locator(`[data-webui-widget-id="${nativeCase}-preview-slot"]`)
      await nested.locator('[data-preview-status="not_selected"]').waitFor({timeout:10000})
      assert.equal(await nested.locator('iframe').count(),0)
    }
  }
  if(nativeCase==='museum'){
    await row(otherSelection).scrollIntoViewIfNeeded()
    await row(otherSelection).focus()
    await row(otherSelection).press('Enter',{timeout:15000})
  }else await row(otherSelection).click({timeout:15000})
  await detail.getByText(otherReference,{exact:true}).waitFor({timeout:8000})
  assert.equal(await row(currentSelection).getAttribute('aria-current'),'step')
  assert.equal((await snapshot(page)).webspace,'desktop');assert.equal((await snapshot(child)).revision,revision)
  await page.screenshot({path:path.join(output,nativeCase?`${revision}-${width}-inline.png`:`${width}-inline.png`),animations:'disabled'})
  checks.push({check:'live_exact_interactive_preview',width,parent:parentBefore,child:childBefore,owner:exact,dimensions,
    ...(authorityNative?{authority:ownerReceipt.authority_publication}:installedNative?{installedAuthority:ownerReceipt.artifact}:{})})
  console.log(JSON.stringify({check:'live_exact_interactive_preview',width,revision:childBefore.revision}))
  return {context,page,panel,iframe,child,expandedInstalled}
}
async function nativeContinuity(witness,width,revision){
  const {page,child}=witness
  const detail=child.locator(`[data-webui-widget-id="${surface}-inspection"]`)
  const chat=child.locator(`[data-webui-widget-id="${nativeCase}-dialogue"] textarea`)
  const mode=id=>child.locator(`[data-webui-widget-id="workspace-mode-switcher"] [data-command-id="${id}"]`)
  const peer=id=>child.locator(`[data-region-peer="${id}"]`)
  const task=spec.task
  const status=()=>child.locator(`[data-task-id="${task}"]`).getAttribute('data-task-status')
  assert.equal(await status(),'running')
  if(nativeCase==='pm'){
    assert.equal(await child.locator('[data-task-id="operation-site-12"]').getAttribute('data-task-status'),'completed')
    assert.equal(await child.locator('[data-task-id="external-acceptance-unbound"]').getAttribute('data-task-status'),'unknown')
  }else if(nativeCase==='museum'){
    assert.equal(await child.locator('[data-task-id="lighting-4"]').getAttribute('data-task-status'),'failed')
    assert.equal(await child.locator('[data-task-id="handoff-unbound"]').getAttribute('data-task-status'),'unknown')
  }
  if(await peer('dialogue').isVisible())await peer('dialogue').click()
  await chat.fill('Unsent generated workspace draft',{timeout:15000})
  if(nativeCase==='builder'){
    await mode('pro').click()
    await child.locator('[data-region-id="inspector"]').waitFor({state:'attached',timeout:12000})
    await mode('basic').click()
  }else if(nativeCase==='museum'){
    await mode('handoff').click()
    await child.locator('[data-region-id="goal"]').waitFor({state:'attached',timeout:12000})
    if(await peer('goal').isVisible())await peer('goal').click()
    const disclosure=child.locator('[data-webui-widget-id="workspace-group-handoff-notes"]')
    const expand=disclosure.getByRole('button',{expanded:false})
    await expand.click({timeout:12000})
    await disclosure.locator('[data-webui-widget-id="museum-goal"]').waitFor({timeout:12000})
    await mode('all').click()
    await child.locator('[data-region-id="dialogue"]').waitFor({state:'attached',timeout:12000})
    if(await peer('goal').isVisible())await peer('goal').click()
    await disclosure.locator('[data-webui-widget-id="museum-goal"]').waitFor({timeout:12000})
    await mode('setup').click()
  }else{
    await mode('presentation').click()
    await child.locator('[data-region-id="goal"]').waitFor({state:'attached',timeout:12000})
    assert.equal(await chat.count(),0)
    await mode('work').click()
  }
  if(await peer('dialogue').isVisible() && !await chat.isVisible())await peer('dialogue').click()
  assert.equal(await chat.inputValue({timeout:12000}),'Unsent generated workspace draft')
  if(await peer('result').isVisible())await peer('result').click()
  await detail.getByText(otherReference,{exact:true}).waitFor({timeout:10000})
  assert.equal(await status(),'running')
  assert.equal(await child.locator(`[data-focus-ref="${currentSelection}"]`).first().getAttribute('aria-current'),'step')
  await page.screenshot({path:path.join(output,`native-${revision}-${width}-restored.png`),animations:'disabled'})
  checks.push({check:'actual_generated_source_local_state_modes_and_independent_observations',case:nativeCase,width,revision,
    unsentDraft:true,exactInspection:otherReference,current:currentSelection,operationStatus:await status()})
}
async function nativeDelivery(){
  if(studioNative){
    const base=await api('/fixture/receipts')
    const original=base.authority_publication
    assert.equal(base.authority_head,'001')
    for(const [option,width] of [['result',1440],['dialogue',1440],['dialogue',390]]){
      const staged=await api('/fixture/studio/'+option,'POST')
      const witness=await open(width,width===1440?960:844,staged.revision)
      const {page,child}=witness
      const runtimePlan=await snapshot(child)
      const area=runtimePlan.workspaces.find(row=>row.areas.some(area=>area.id==='dialogue')).areas.find(area=>area.id==='dialogue')
      assert.ok(staged.dialogue_widths.includes(area.size?.preferredPx),'Runtime uses the staged pane preference')
      await nativeContinuity(witness,width,staged.revision)
      const current=await api('/fixture/receipts')
      assert.equal(current.authority_head,original.revision)
      assert.equal(current.studio_revision.base_publication_ref,original.publication_ref)
      await page.screenshot({path:path.join(output,`studio-${option}-${width}.png`),animations:'disabled'})
      checks.push({check:'live_ui_studio_alternative_preserves_exact_native_authority',option,width,staged,
        currentRevision:current.authority_head})
      await witness.context.close();active=undefined
    }
    await api('/fixture/revision/001?advertise=true','POST')
    const restored=await open(390,844,'001')
    assert.equal((await api('/fixture/receipts')).authority_publication.publication_ref,original.publication_ref)
    await restored.context.close();active=undefined
    return
  }
  if(structuralNative){
    // Actual retained current and predecessor are independently materialized.
    // Browsing the historic source cannot replace the current publication.
    for(const [revision,width] of [['002',1440],['001',390],['002',390]]){
      await api('/fixture/revision/'+revision+'?advertise=true','POST')
      const witness=await open(width,width===1440?960:844,revision)
      const {page,child}=witness
      const mode=id=>child.locator(`[data-webui-widget-id="workspace-mode-switcher"] [data-command-id="${id}"]`)
      const initialMode=revision==='002'?'presentation':'work'
      assert.equal(await mode(initialMode).getAttribute('aria-selected'),'true')
      const order=await child.locator('[data-task-id="operation-build-9"], [data-task-id="operation-site-12"]')
        .evaluateAll(rows=>rows.map(row=>row.getAttribute('data-task-id')))
      assert.deepEqual(order,revision==='002'?['operation-site-12','operation-build-9']:['operation-build-9','operation-site-12'])
      const owner=await api('/fixture/receipts')
      assert.equal(owner.authority_head,'002')
      assert.equal(owner.authority_publication.is_current,revision==='002')
      await page.screenshot({path:path.join(output,`structural-${revision}-${width}-initial.png`),animations:'disabled'})
      if(revision==='002')await mode('work').click()
      await nativeContinuity(witness,width,revision)
      checks.push({check:'native_reviewed_structural_successor_retains_historic_authority',revision,width,
        initialMode,order,authority:owner.authority_publication,currentRevision:owner.authority_head})
      await witness.context.close();active=undefined
    }
    return
  }
  for(const revision of authorityNative?['001']:['001','002']){
    if(revision==='002')await api('/fixture/revision/002?advertise=true','POST')
    const views=nativeCase==='museum'?[[1440,960,{lang:'en',theme:'light'}],[390,844,{lang:'ru',theme:'dark'}],
      [320,780,{lang:'ru',theme:'light'}]]:[[1440,960,{}],[390,844,{}]]
    for(const [width,height,options] of views){
      const witness=await open(width,height,revision,options)
      await nativeContinuity(witness,width,revision)
      if(nativeCase==='museum'){
        const {page,child}=witness
        const mode=child.locator('[data-webui-widget-id="workspace-mode-switcher"] [data-command-id="handoff"]')
        const display=await child.evaluate(()=>{
          const a=window.ng?.getComponent(document.querySelector('app-root')),y=a?.ydoc
          const schema=y?.toJSON?.(y?.getPath?.('ui/application/desktop/pageSchema'))
          return {
          lang:document.documentElement.lang,theme:document.documentElement.getAttribute('data-adaos-theme'),
          storedLang:localStorage.getItem('adaos_lang'),
          modeLabels:schema?.widgets?.find(widget=>widget.id==='workspace-mode-switcher')?.inputs?.buttons,
          width:innerWidth,scroll:document.documentElement.scrollWidth,
          modeRail:(()=>{
            const rail=document.querySelector('[data-webui-widget-id="workspace-mode-switcher"] .command-tabs')
            const bounds=rail.getBoundingClientRect()
            return [...rail.querySelectorAll('[role="tab"]')].map(el=>{
              const label=el.querySelector('.command-tabs__label'),rect=el.getBoundingClientRect()
              return {id:el.dataset.commandId,clipped:label.scrollWidth>label.clientWidth+2,
                reachable:rect.left>=bounds.left-1&&rect.right<=bounds.right+1}
            })
          })(),
          textCards:[...document.querySelectorAll('.note-card-main:not(:has(.note-card-image, .note-card-icon, .note-card-initials, .note-card-preview))')].map(el=>({
            height:el.getBoundingClientRect().height,content:[...el.children].reduce((sum,child)=>sum+child.getBoundingClientRect().height,0)
          })),
          marks:[...document.querySelectorAll('.collection-state-tags > span')].map(el=>({
            height:el.getBoundingClientRect().height,lineHeight:Number.parseFloat(getComputedStyle(el).lineHeight),text:el.textContent.trim()
          }))
        }})
        await writeFile(path.join(output,`heldout-${width}-display.json`),JSON.stringify(display,null,2))
        assert.equal(display.lang,options.lang);assert.equal(display.theme,options.theme)
        assert.match(await mode.innerText(),options.lang==='ru'?/Проверка готовности к передаче/i:/Handoff review/i)
        assert.ok(display.scroll<=display.width+2,'Held-out child must not overflow horizontally')
        assert.ok(display.modeRail.length===3&&display.modeRail.every(tab=>!tab.clipped&&tab.reachable),
          'Every long localized mode label must fit and be visually reachable')
        if(width<500)assert.ok(display.textCards.length>0&&display.textCards.every(card=>card.height<=card.content+40),
          'Text-only compact evidence cards must not allocate an empty media/preview slot')
        assert.ok(display.marks.length>=2 && display.marks.every(m=>m.height<=m.lineHeight*2+8),'Card state markers must not stretch into visual placeholders')
        await page.screenshot({path:path.join(output,`heldout-${width}-${options.lang}-${options.theme}.png`),animations:'disabled'})
        checks.push({check:'held_out_localized_adaptive_presentation',width,display})
      }
      await witness.context.close();active=undefined
    }
  }
}
async function installedAutomationRetry(){
  const failed=await api('/fixture/automation-retry/receipt')
  assert.equal(failed.status,'failed');assert.equal(failed.authoring_invocations,1)
  assert.equal(failed.offer.model_policy,'forbid');assert.equal(failed.offer.source_task_id,failed.source_task_id)
  assert.equal(failed.offer.timeout_seconds,60);assert.ok(failed.offer.next_timeout_seconds>60)
  assert.ok(failed.first_report.errors.every(error=>error.includes('packaged pytest timed out')))
  if(activityWorkerWitness){
    const narrow=await openPage(390,844,{lang:'ru',theme:'dark'})
    const recovery=narrow.page.locator('[data-webui-widget-id="activity-builder-build-recovery"]')
    await recovery.getByRole('heading',{name:'Новая версия ещё не готова',exact:true}).waitFor({timeout:45000})
    await recovery.getByText('Builder остановился на проверках новой версии.',{exact:true}).waitFor({timeout:20000})
    const action=recovery.getByRole('button',{name:'Посмотреть, как продолжить',exact:true})
    await action.waitFor({timeout:15000})
    const small=await action.boundingBox()
    assert.ok(small&&small.x>=0&&small.x+small.width<=392,'Localized recovery action must fit at 390 px')
    await narrow.page.screenshot({path:path.join(output,'automation-failed-recovery-compact-ru.png'),animations:'disabled'})
    await narrow.context.close();active=undefined
  }
  const {context,page}=await openPage(1440,960,{lang:'en',theme:'light'})
  const args={object_type:'scenario',object_id:'cw_retry_check',webspace_id:'desktop'}
  const displayed=await toolRead('builder_sdk_control_skill:get_automation',{...args,include_validation_retry:true})
  assert.equal(displayed.status,'failed');assert.deepEqual(displayed.validation_retry,failed.offer)
  const workbench=()=>toolRead('builder_sdk_control_skill:get_workbench',args)
  const steps=page.locator('[data-webui-widget-id="activity-builder-steps"]')
  let command=page.locator('[data-webui-widget-id="design-primary-actions"] [data-command-id="implement"]')
  let observedFailure
  if(activityWorkerWitness){
    observedFailure=await workbench()
    assert.equal(observedFailure.activity.current_ref,'build')
    assert.equal(observedFailure.activity.moments.build.status,'failed')
    assert.equal(observedFailure.activity.moments.prototype.completed,true)
    assert.equal(observedFailure.activity.moments.try.completed,false)
    assert.equal(observedFailure.activity.moments.release.completed,false)
    const current=steps.locator('[data-focus-ref="build"]')
    await current.waitFor({timeout:45000});assert.equal(await current.getAttribute('aria-current'),'step')
    const recovery=page.locator('[data-webui-widget-id="activity-builder-build-recovery"]')
    await recovery.getByRole('heading',{name:'The new version isn’t ready',exact:true}).waitFor({timeout:30000})
    await recovery.getByText('Builder stopped at the checks for the new version.',{exact:true}).waitFor({timeout:20000})
    assert.doesNotMatch(await recovery.innerText(),/packaged pytest timed out|without new generation/)
    const recoveryRect=await recovery.boundingBox()
    const planRect=await page.locator('[data-webui-widget-id="activity-builder-build-plan"]').boundingBox()
    assert.ok(recoveryRect&&planRect&&recoveryRect.y<planRect.y,'Put the recovery decision before the plan')
    await page.locator('[data-webui-widget-id="activity-builder-build-observation"]').waitFor({state:'hidden',timeout:15000})
    command=recovery.getByRole('button',{name:'See how to continue',exact:true})
  }else{
    await page.locator('[data-webui-widget-id="design-result-automation"]').getByText(/packaged pytest timed out/).first().waitFor({timeout:45000})
  }
  await page.screenshot({path:path.join(output,'automation-failed-result.png'),animations:'disabled'})
  if(activityWorkerWitness){
    const mode=page.locator('[data-webui-widget-id="activity-builder-mode"]')
    await mode.locator('[data-command-id="detailed"]').click({timeout:15000})
    const raw=page.locator('[data-webui-widget-id="design-result-automation"]')
    await raw.getByText(/packaged pytest timed out/).first().waitFor({timeout:25000})
    await page.screenshot({path:path.join(output,'automation-failed-pro-diagnostics.png'),animations:'disabled'})
    await mode.locator('[data-command-id="basic"]').click({timeout:15000})
    await command.press('Enter',{timeout:30000})
  }else await command.click({timeout:30000})
  const repeat=page.locator('[data-webui-widget-id="automation-repeat-checks"] [data-command-id="repeat"]')
  await repeat.waitFor({timeout:45000})
  assert.match(await repeat.innerText(),/Repeat checks/i)
  await page.screenshot({path:path.join(output,'automation-repeat-checks-offer.png'),animations:'disabled'})
  // A changed artifact address is denied by the actual owner, not by the page.
  const stale={...failed.offer,candidate_digest:'sha256:'+'0'.repeat(64)}
  const result=await fetch(new URL('/api/tools/call',core),{method:'POST',
    headers:{'X-AdaOS-Token':'fixture-workspace-preview','Content-Type':'application/json'},
    body:JSON.stringify({tool:'builder_sdk_control_skill:retry_failed_automation',
      arguments:{...args,expected_validation_retry:stale},context:{webspace_id:'desktop',current_scenario:'builder'},
      intent:'mutation',dev:false,request_id:'cw-retry-stale-offer',idempotency_key:'cw-retry-stale-offer'})})
  const rejection=await result.json()
  assert.ok(!result.ok||rejection.ok===false||rejection.result?.ok===false)
  const unchanged=await api('/fixture/automation-retry/receipt')
  assert.equal(unchanged.current_task_id,failed.source_task_id);assert.equal(unchanged.authoring_invocations,1)
  assert.deepEqual(unchanged.offer,failed.offer)
  checks.push({check:'actual_installed_failed_result_and_exact_repeat_offer',failed,staleDenied:true,
    ...(observedFailure?{purposefulOwnerObservation:observedFailure.activity}:{})})
  await repeat.click({timeout:15000})
  let final
  for(let count=0;count<90;count++){
    final=await api('/fixture/automation-retry/receipt')
    if(final.current_task_id!==failed.source_task_id&&['completed','failed','cancelled'].includes(final.status))break
    await new Promise(resolve=>setTimeout(resolve,3000))
  }
  assert.equal(final.status,'completed');assert.equal(final.task_status,'completed')
  assert.notEqual(final.current_task_id,failed.source_task_id)
  assert.equal(final.authoring_invocations,1);assert.equal(final.same_test_bytes,true)
  assert.equal(final.execution_strategy,'preserved_candidate')
  assert.equal(final.continuation_checkpoint.source_task_id,failed.source_task_id)
  assert.equal(final.continuation_checkpoint.candidate_digest,failed.offer.candidate_digest)
  assert.equal(final.continuation_checkpoint.model_policy,'forbid')
  assert.equal(final.continuation_checkpoint.preflight_digest,failed.offer.preflight_digest)
  assert.equal(final.continuation_checkpoint.source_snapshot_digest,failed.offer.source_snapshot_digest)
  assert.equal(final.continuation_checkpoint.validation_budget.packaged_pytest_wall_seconds,failed.offer.next_timeout_seconds)
  assert.equal(final.retry_report.ok,true)
  assert.equal(final.validation_usage.status,'not_applicable')
  assert.equal(final.validation_usage.model_tokens,0)
  assert.equal(final.validation_usage.billable_tokens,0)
  assert.equal(final.validation_usage.execution_strategy,'preserved_candidate')
  assert.equal(final.production_publication,false)
  assert.equal(final.retained_source_digest,failed.retained_source_digest)
  assert.equal(final.prototype_revision,failed.prototype_revision)
  assert.deepEqual(final.original_failure,failed.original_failure)
  assert.equal(final.offer,null)
  const observed=await toolRead('builder_sdk_control_skill:get_automation',{...args,include_validation_retry:true})
  assert.equal(observed.status,'completed');assert.equal(observed.validation_retry,null)
  await repeat.waitFor({state:'hidden',timeout:35000})
  let observedCompletion
  if(activityWorkerWitness){
    observedCompletion=await workbench()
    // This witness runs validation, not activation. Worker success must
    // not advance the person's stage or imply a ready or released version.
    assert.equal(observedCompletion.activity.current_ref,'build')
    assert.equal(observedCompletion.activity.moments.build.status,'working')
    assert.equal(observedCompletion.activity.moments.build.completed,false)
    assert.equal(observedCompletion.activity.moments.try.completed,false)
    assert.equal(observedCompletion.activity.moments.release.completed,false)
    assert.equal(observedCompletion.activity.moments.prototype.completed,true)
    await page.keyboard.press('Escape')
    const current=steps.locator(`[data-focus-ref=${JSON.stringify(observedCompletion.activity.current_ref)}][aria-current="step"]`)
    await current.waitFor({timeout:35000})
    await page.locator('[data-webui-widget-id="activity-builder-build-recovery"]').waitFor({state:'hidden',timeout:35000})
  }
  await page.screenshot({path:path.join(output,'automation-retained-checks-completed.png'),animations:'disabled'})
  checks.push({check:'actual_browser_repeat_checks_reuses_candidate_without_authoring',final,owner:observed,
    ...(observedCompletion?{purposefulOwnerObservation:observedCompletion.activity}:{})})
  await context.close();active=undefined
}
async function installedNativeDelivery(){
  const owner=await api('/fixture/native-authoring/'+nativeCase)
  assert.equal(owner.status,'published_prototype')
  assert.equal(owner.acceptance_required,true);assert.equal(owner.accepted,false)
  assert.equal(owner.oracle.status,'passed')
  assert.equal(owner.preview.status,'ready')
  const revision=owner.artifact.revision
  for(const [width,height,options] of [[1440,960,{lang:'en',theme:'light'}],[390,844,{lang:'ru',theme:'dark'}]]){
    const witness=await open(width,height,revision,options)
    const {page,child}=witness
    await nativeContinuity(witness,width,revision)
    const parent=await snapshot(page)
    assert.equal(parent.scenario,'builder');assert.equal(parent.selection,targetScenario)
    if(width===1440){
      await chooseProfile(page,'detailed')
      await page.locator('[data-webui-widget-id="builder-runtime-revisions"]').waitFor({timeout:15000})
      await chooseProfile(page,'basic')
      await page.locator('[data-webui-widget-id="builder-runtime-revisions"]').waitFor({state:'hidden',timeout:15000})
      assert.equal((await snapshot(child)).revision,revision)
      await child.locator(`[data-webui-widget-id="${surface}-inspection"]`).getByText(otherReference,{exact:true}).waitFor({timeout:10000})
    }else{
      assert.equal(witness.expandedInstalled,true)
      const original=await witness.iframe.getAttribute('src')
      await witness.panel.locator('button.expand').click({timeout:15000})
      await page.waitForFunction(()=>!document.fullscreenElement,null,{timeout:12000})
      assert.equal(await witness.iframe.getAttribute('src'),original)
      assert.equal((await snapshot(child)).revision,revision)
      assert.equal(await child.locator(`[data-focus-ref="${otherSelection}"]`).first().getAttribute('aria-pressed'),'true')
      await page.locator('[data-region-peer="conversation"]').click({timeout:15000})
      const draft=page.locator('[data-webui-widget-id="design-conversation-side-task"] textarea')
      await draft.fill('Unsent installed native dialogue',{timeout:15000})
      await page.locator('[data-region-peer="main"]').click({timeout:15000})
      await page.locator('[data-region-peer="conversation"]').click({timeout:15000})
      assert.equal(await draft.inputValue(),'Unsent installed native dialogue')
    }
    const display=await page.evaluate(()=>({
      language:document.documentElement.lang,theme:document.documentElement.getAttribute('data-adaos-theme'),
      width:innerWidth,scroll:document.documentElement.scrollWidth,
      header:document.querySelector('[data-webui-widget-id="design-workbench-header"]')?.textContent?.trim().slice(0,400),
      status:document.querySelector('[data-webui-widget-id="design-current-work"]')?.textContent?.trim().slice(0,400)
    }))
    assert.equal(display.language,options.lang);assert.equal(display.theme,options.theme)
    assert.ok(display.scroll<=display.width+2)
    await page.screenshot({path:path.join(output,`installed-native-${nativeCase}-${width}.png`),animations:'disabled'})
    checks.push({check:'actual_installed_native_builder_sdk_delivery_and_workbench_continuity',case:nativeCase,width,
      owner:owner.artifact,executionAdapter:owner.execution_adapter,display})
    await witness.context.close();active=undefined
  }
}
async function decisions(witness){
  const {page}=witness, decision=kind=>page.locator(`[data-webui-widget-id="host-decision-${kind}"]`)
  const initial=await api('/fixture/decision-receipt')
  assert.equal(initial.revision,'001');assert.equal(initial.selection,'artifact-work-r2')
  assert.equal(initial.projections.current.status,'awaiting_decision')
  assert.equal(initial.projections.stale.response_id,null)
  // First try the obsolete address. The fresh canonical list must not open
  // the unrelated current option set or submit any choice.
  const stale=decision('stale').getByRole('button',{name:/Review decision|Рассмотреть решение|Проверить решение/i})
  await stale.click({timeout:15000})
  await page.getByText(/This exact decision is no longer available|Это точное решение больше недоступно|Это решение больше недоступно/i).first().waitFor({timeout:15000})
  assert.equal(await page.locator('.pending-actions-panel:visible .pending-action-item__actions button:visible').count(),0)
  const rejected=await api('/fixture/decision-receipt')
  assert.equal(rejected.revision,'001');assert.equal(rejected.semantic_now,initial.semantic_now)
  assert.equal(rejected.projections.current.response_id,null)
  checks.push({check:'stale_exact_decision_address_cannot_substitute_current',revision:rejected.revision})
  const current=decision('current').getByRole('button',{name:/Review decision|Рассмотреть решение|Проверить решение/i})
  await current.click({timeout:15000})
  const panel=page.locator('.pending-actions-panel:visible').last()
  await panel.getByText('Which option should be applied?',{exact:true}).first().waitFor({timeout:20000})
  assert.equal(await panel.locator('.pending-action-item').count(),1)
  await page.screenshot({path:path.join(output,'actual-pending-decision.png'),animations:'disabled'})
  await panel.getByRole('button',{name:/1\. Inspect prior exact edition initially/}).click({timeout:15000})
  let committed
  for(let attempt=0;attempt<60;attempt++){
    committed=await api('/fixture/decision-receipt')
    if(committed.projections.current.dispatch_status==='succeeded'&&
      committed.projections.current.interaction_status==='completed'&&committed.dispatches.length===1)break
    await new Promise(resolve=>setTimeout(resolve,500))
  }
  assert.equal(committed.projections.current.dispatch_status,'succeeded')
  assert.equal(committed.projections.current.interaction_status,'completed')
  assert.equal(committed.projections.current.attempt_count,1)
  assert.equal(committed.projections.current.actor_id,'user:cw-preview-owner')
  assert.equal(committed.revision,'002');assert.equal(committed.selection,'artifact-old-r1')
  assert.equal(committed.only_local_selection_changed,true)
  assert.equal(committed.projections.stale.response_id,null)
  assert.equal(committed.dispatches.length,1)
  checks.push({check:'canonical_browser_decision_commits_exact_real_semantic_option',receipt:committed})
  await witness.context.close();active=undefined
  const reopened=await open(390,844)
  const restored=reopened.page.locator('[data-webui-widget-id="host-decision-current"]')
  await restored.locator('[data-task-status="completed"]').waitFor({timeout:15000})
  assert.equal(await restored.getByRole('button',{name:/Review decision|Рассмотреть решение|Проверить решение/i}).count(),0)
  const durable=await api('/fixture/decision-receipt')
  assert.equal(durable.semantic_now,committed.semantic_now)
  assert.equal(durable.projections.current.dispatch_id,committed.projections.current.dispatch_id)
  assert.equal(durable.projections.current.attempt_count,1)
  await reopened.context.close();active=undefined
  checks.push({check:'reopened_decision_observes_one_durable_owner_effect',dispatch:durable.projections.current.dispatch_id})
}
async function reviewNativeEvolution(){
  const proof=await api('/fixture/native-activity-proof')
  const read=()=>api('/fixture/decision-receipt')
  const initial=await read()
  const en={lang:'en',theme:'light'},ru={lang:'ru',theme:'dark'}
  const view=await openPage(1440,960,en)
  const {page,context}=view
  const openReview=(browserPage,kind)=>browserPage.locator(`[data-webui-widget-id="host-decision-${kind}"]`)
    .getByRole('button',{name:/Review decision|Рассмотреть решение|Проверить решение/i}).click({timeout:15000})
  async function facts(panel,locale,expectedChoice){
    const review=panel.locator('ada-pending-action-review')
    const headline=locale==='ru'?'Что изменится в каждом варианте':'What each choice changes'
    await review.getByRole('region',{name:headline,exact:true}).waitFor({timeout:15000})
    const beforeLabel=locale==='ru'?'До':'Before',afterLabel=locale==='ru'?'После':'After'
    assert.match(await review.innerText(),/001/)
    assert.equal(await review.locator('[data-review-choice]').count(),2)
    const chosen=review.locator(`[data-review-choice="${expectedChoice}"]`)
    for(const [property,previous,updated] of [
      ['fixture.initial_selection_ref','builder','site-studio'],
      ['title.en','Conference interpretation service','Conference interpreting · first-user demo'],
      ['title.ru','Сервис устного перевода конференций','Синхронный перевод · демонстрация для первого пользователя'],
    ]){
      const fact=chosen.locator(`[data-review-property="${property}"]`)
      assert.equal(await fact.locator('.before dt').innerText(),beforeLabel)
      assert.equal(await fact.locator('.after dt').innerText(),afterLabel)
      assert.equal(await fact.locator('.before dd').innerText(),previous)
      assert.equal(await fact.locator('.after dd').innerText(),updated)
    }
    const smaller=review.locator(`[data-review-choice]:not([data-review-choice="${expectedChoice}"])`)
    assert.equal(await smaller.locator('[data-review-property]').count(),2)
    assert.equal(await smaller.locator('[data-review-property="fixture.initial_selection_ref"]').count(),0)
    const metrics=await review.locator('dd').evaluateAll(nodes=>nodes.map(el=>({
      width:el.clientWidth,scrollWidth:el.scrollWidth,display:getComputedStyle(el).display,
    })))
    assert.ok(metrics.length===10&&metrics.every(el=>el.width>0&&el.scrollWidth<=el.width+1&&el.display!=='none'))
    assert.equal((await read()).revision,'001','Reviewing facts does not apply the proposed effect')
    return {locale,choice:expectedChoice,completeFacts:metrics.length,compact:locale==='ru',appliedBeforeConfirmation:false}
  }
  async function inspected(witness,receipt,fromRevision,lang,selected){
    const preview=witness.page.locator('[data-webui-widget-id="host-preview"]')
    await preview.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const child=await(await preview.locator('iframe').elementHandle()).contentFrame()
    const at=id=>child.locator(`[data-webui-widget-id="${id}"]`)
    const result=child.locator('[data-region-peer="result"]')
    if(await result.isVisible())await result.click()
    await at('activity-'+proof.activity_id+'-goal').waitFor({timeout:45000})
    const rendered=await snapshot(child)
    assert.equal(rendered.scenario,targetScenario);assert.equal(rendered.revision,fromRevision)
    const observation=(await api('/fixture/receipts')).receipts.at(-1).observed.destination
    assert.equal(rendered.fingerprint,'prototype_sha256_'+observation.expected_ui_digest.slice(7))
    const text=receipt.context_observed[lang]
    const escaped=text.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')
    const heading='activity-'+proof.activity_id+(proof.copy_witness.moment_ref?'-'+proof.copy_witness.moment_ref+'-heading':'-goal')
    await at(heading).getByText(new RegExp(escaped,'i')).first().waitFor({timeout:20000})
    const record=Object.values(proof.records).find(row=>row.id===selected)
    await at(proof.inspection+'-inspection').getByText(record.evidence[lang],{exact:true}).waitFor({timeout:20000})
    assert.equal(await at(proof.inspection).locator('[data-focus-ref=builder]').getAttribute('aria-current'),'step')
    for(const observed of proof.operation_observations){
      assert.equal(await at(observed.surface_id).locator(`[data-task-id="${observed.id}"]`).getAttribute('data-task-status'),observed.status)
    }
    return {revision:rendered.revision,fingerprint:rendered.fingerprint,language:lang,selected,context:text}
  }
  assert.equal(initial.revision,'001');assert.equal(initial.semantic_now,initial.semantic_before)
  assert.equal(initial.provider_calls,0);assert.ok(initial.retained_model_job)
  if(authorityNative){
    assert.equal(initial.native_authority.current,initial.native_authority.prior)
    assert.equal(initial.native_authority.same_source_tree,true)
  }
  const original=await inspected(view,initial,'001','en',proof.initial)
  await page.screenshot({path:path.join(output,'native-review-original.png'),animations:'disabled'})
  await openReview(page,'stale')
  await page.getByText(/This exact decision is no longer available|Это точное решение больше недоступно/i).first().waitFor({timeout:15000})
  assert.equal((await read()).projections.stale.response_id,null)

  const panel=page.locator('.pending-actions-panel:visible').last()
  async function waitFor(kind,status){
    for(let i=0;i<60;i++){
      const current=await read()
      if(current.projections[kind].dispatch_status===status&&current.dispatches.some(row=>row.dispatch_id===current.projections[kind].dispatch_id))return current
      await new Promise(resolve=>setTimeout(resolve,500))
    }
    return assert.fail(`Canonical native proposal decision ${kind} did not settle as ${status}`)
  }
  await openReview(page,'refine')
  await panel.getByText('Which option should be applied?',{exact:true}).first().waitFor({timeout:20000})
  const evidence=[]
  if(reviewEvidenceWitness){
    evidence.push(await facts(panel,'en',initial.options.refine[0].option_id))
    await page.screenshot({path:path.join(output,'native-review-exact-delta-en.png'),animations:'disabled'})
  }
  await panel.getByRole('button',{name:/Refine the options/i}).click({timeout:15000})
  const refined=await waitFor('refine','cancelled')
  assert.equal(refined.revision,'001');assert.equal(refined.semantic_now,initial.semantic_before)
  assert.equal(refined.generation,initial.generation);assert.equal(refined.projections.current.response_id,null)
  if(authorityNative)assert.deepEqual(refined.native_authority,initial.native_authority)
  const close=panel.locator('.pending-actions-panel__header button[aria-label]')
  if(await close.isVisible())await close.click()
  await page.screenshot({path:path.join(output,'native-review-refined-without-change.png'),animations:'disabled'})
  checks.push({check:'retained_native_proposal_original_and_explicit_refinement_without_change',original,
    exactProposal:initial.proposal_digest,priorBuilderModelJob:initial.retained_model_job,staleDeclined:true,
    refine:refined.projections.refine})

  let chooser=view
  if(reviewEvidenceWitness){
    await context.close();active=undefined
    chooser=await openPage(390,844,ru)
  }
  await openReview(chooser.page,'current')
  const currentPanel=chooser.page.locator('.pending-actions-panel:visible').last()
  await currentPanel.getByText('Which option should be applied?',{exact:true}).first().waitFor({timeout:20000})
  await currentPanel.getByRole('button',{name:/2\. Update only the translated context/}).waitFor({timeout:15000})
  if(reviewEvidenceWitness){
    evidence.push(await facts(currentPanel,'ru',initial.options.current[0].option_id))
    await chooser.page.screenshot({path:path.join(output,'native-review-exact-delta-ru.png'),animations:'disabled'})
  }
  await chooser.page.screenshot({path:path.join(output,'native-review-choices.png'),animations:'disabled'})
  const choose=currentPanel.getByRole('button',{name:/1\. Propose only the initial local inspection/})
  await choose.scrollIntoViewIfNeeded({timeout:15000})
  await choose.press('Enter',{timeout:15000})
  const adopted=await waitFor('current','succeeded')
  assert.equal(adopted.projections.current.actor_id,'user:cw-preview-owner')
  assert.equal(adopted.projections.current.attempt_count,1)
  assert.equal(adopted.revision,'002');assert.equal(adopted.generation,initial.generation+1)
  assert.equal(adopted.semantic_now,adopted.expected_successor)
  assert.ok(adopted.only_reviewed_changes&&adopted.matches_retained_artifact)
  assert.equal(adopted.projections.stale.response_id,null);assert.equal(adopted.dispatches.length,2)
  assert.equal(adopted.automation_started,false);assert.equal(adopted.prototype_accepted,false)
  assert.equal(adopted.release_changed,false);assert.equal(adopted.provider_calls,0)
  if(authorityNative){
    assert.notEqual(adopted.native_authority.current,adopted.native_authority.prior)
    assert.equal(adopted.native_authority.current,adopted.native_authority.expected)
    assert.equal(adopted.native_authority.predecessor,initial.native_authority.current)
    assert.equal(adopted.native_authority.same_source_tree,true)
    assert.equal(adopted.native_authority.same_runtime_records,true)
  }
  await chooser.context.close();active=undefined

  // The actual owner materializes the newly retained revision. The test only
  // requests inspection; the source and decision were committed by the owner.
  const next=await api('/fixture/revision/002?advertise=true','POST')
  assert.equal(next.destination.expected_revision,'002')
  const renders=[]
  for(const [width,height,options] of [[1440,960,en],[390,844,ru]]){
    const reopened=await openPage(width,height,options)
    renders.push(await inspected(reopened,adopted,'002',options.lang,proof.followup))
    await reopened.page.screenshot({path:path.join(output,`native-review-adopted-${options.lang}.png`),animations:'disabled'})
    await reopened.context.close();active=undefined
  }
  const durable=await read()
  assert.equal(durable.semantic_now,adopted.semantic_now)
  assert.deepEqual(durable.dispatches,adopted.dispatches)
  checks.push({check:'human_ui_selects_exact_retained_builder_proposal_and_real_successor_renders',renders,
    revision:durable.revision,semanticDigest:durable.semantic_now,artifactDigest:durable.artifact_digest,
    priorBuilderModelJob:durable.retained_model_job,acceptedEffect:durable.projections.current,noSubsequentModelCalls:true,
    noAutomationOrPublication:true,realUserAcceptance:false,...(authorityNative?{nativeAuthority:durable.native_authority}:{})})
  if(reviewEvidenceWitness)checks.push({check:'shared_decision_evidence_shows_exact_before_after_without_effect',evidence})
}
async function chooseProfile(page,option){
  const header=page.locator('[data-webui-widget-id="design-workbench-header"]')
  let trigger=header.locator('[data-command-id="view-profile"]')
  if(!await trigger.isVisible()){
    await header.locator('.auto-overflow__more').click({timeout:10000})
    trigger=page.locator('ion-popover [data-command-id="view-profile"]:visible').last()
  }
  await trigger.click({timeout:10000})
  await page.locator(`ion-popover [data-command-option="${option}"]:visible`).last().click({timeout:10000})
}
const slot=lock=>Object.values(lock.slots).find(row=>row.project_id==='adaos_builder')
async function boundDecisions(){
  const witness=await openPage(1440,960)
  const {context,page}=witness
  const brief = 'Live captions for the conference in English and Spanish.'
  const initial=await api('/fixture/decision-receipt')
  const bound=await api('/fixture/decision-binding-receipt')
  const owner=bound.binding.bindings[0].owner_address
  assert.equal(bound.binding.bindings[0].surface_ref,'surface:pm-next')
  assert.deepEqual(owner.decision_address,initial.addresses.current.address)
  assert.equal(initial.revision,'001')
  const exactPath='/api/node/yjs/webspaces/desktop/conversation/decision-observation'
  const observe=address=>api(exactPath+'?'+new URLSearchParams({node_id:'cw-preview-node',address:JSON.stringify(address)}))
  const stale=await observe(initial.addresses.stale.address)
  assert.equal(stale.task.status,'unknown');assert.equal(stale.next_action,null)
  const observed=await observe(owner.decision_address)
  assert.equal(observed.task.status,'input_required')
  assert.deepEqual(observed.next_action,initial.addresses.current)
  const buildTask=page.locator('[data-webui-widget-id="pm-operation"] [data-task-id="'+bound.operations["pm-operation"]+'"]')
  const siteTask=page.locator('[data-webui-widget-id="pm-site-operation"] [data-task-id="'+bound.operations["pm-site-operation"]+'"]')
  if (pmRehearsal) {
    await buildTask.and(page.locator('[data-task-status="unknown"]')).waitFor({timeout: 40000})
    await siteTask.and(page.locator('[data-task-status="unknown"]')).waitFor({timeout: 40000})
    const dialogue = page.locator('[data-webui-widget-id="pm-dialogue"]')
    const composer = dialogue.locator('textarea')
    await composer.fill(brief)
    await composer.press('Enter')
    await dialogue.getByText(brief, {exact: true}).waitFor({timeout: 30000})
    await dialogue.getByText(/Brief saved|Бриф сохранён/).waitFor({timeout: 15000})
    assert.equal(await buildTask.getAttribute('data-task-status'), 'unknown')
    assert.equal(await siteTask.getAttribute('data-task-status'), 'unknown')
    await page.screenshot({path: path.join(output, 'pm-rehearsal-brief.png'), animations: 'disabled'})
    await dialogue.getByRole('button', {name: /Approve brief and start rehearsal|Согласовать бриф и начать репетицию/}).click()
    await dialogue.getByText(/Rehearsal requested|Репетиция запрошена/).waitFor({timeout: 15000})
    checks.push({check: 'pm_rehearsal_saves_and_explicitly_approves_the_presented_brief'})
  }
  await buildTask.and(page.locator('[data-task-status="running"]')).waitFor({timeout:40000})
  await siteTask.and(page.locator('[data-task-status="completed"]')).waitFor({timeout:40000})
  if (pmRehearsal) {
    checks.push({check: 'pm_rehearsal_approval_dispatches_two_sandbox_owner_requests'})
    const results = page.locator('[data-webui-widget-id="workspace-group-results"]')
    const analytics = results.locator('[data-webui-widget-id="workspace-group-analytics"]')
    const chart = analytics.locator('[data-webui-widget-id="example-trend"] ada-metric-chart-widget')
    await chart.getByRole('heading', {name: /Sample trend.*fixture/}).waitFor()
    assert.equal(await chart.locator('svg.chart circle.dot').count(), 2)
    const segments = await chart.locator('svg.chart polyline.line').evaluateAll(lines =>
      lines.map(line => line.getAttribute('points').trim().split(/\s+/).length))
    assert.deepEqual(segments, [1, 1])
    await analytics.screenshot({path: path.join(output, 'pm-nested-analytics.png'), animations: 'disabled'})
    checks.push({check: 'nested_metric_series_uses_the_native_chart_and_preserves_a_missing_slot'})
    const modes = page.locator('[data-webui-widget-id="workspace-mode-switcher"]')
    await modes.getByText('Presentation', {exact: true}).click()
    await page.locator('[data-webui-widget-id="pm-goal"]').waitFor({state: 'visible'})
    await chart.locator('svg.chart').waitFor({state: 'visible'})
    assert.equal(await buildTask.getAttribute('data-task-status'), 'running')
    assert.equal(await siteTask.getAttribute('data-task-status'), 'completed')
    await page.screenshot({path: path.join(output, 'pm-rehearsal-presentation.png'), animations: 'disabled'})
    await modes.getByText('Work', {exact: true}).click()
    await page.locator('[data-webui-widget-id="pm-dialogue"]').getByText(brief, {exact: true}).waitFor()
    checks.push({check: 'pm_rehearsal_modes_preserve_the_brief_and_independent_owner_observations'})
  }
  const selectResult = (target, id) => target.locator(`[data-focus-ref="${id}"]`).first().click({timeout: 15000})
  const siteResult = page.locator(pmRehearsal ? '[data-webui-widget-id="site-edition-current"]' : '[data-webui-widget-id="executors-inspection"]')
  if (pmRehearsal) {
    const viewer = page.locator('[data-webui-widget-id="executors"]')
    await viewer.locator('[data-focus-ref="executor-site"]').getByText(/^(Revision|Редакция): 02$/).waitFor()
    await viewer.locator('[data-focus-ref="executor-site-prior"]').getByText(/^(Revision|Редакция): 01$/).waitFor()
    await siteResult.getByText('site:landing/rev-12', {exact: true}).waitFor({timeout: 12000})
    await viewer.locator('[data-webui-widget-id="pm-next"]').getByText('Which option should be applied?', {exact: true}).waitFor({timeout: 30000})
    const staleWithQuestion = await api(exactPath + '?' + new URLSearchParams({
      node_id: 'cw-preview-node', address: JSON.stringify(initial.addresses.stale.address), include_question: 'true',
    }))
    assert.equal(staleWithQuestion.task.message, undefined)
    assert.equal(staleWithQuestion.next_action, null)
    await selectResult(page, 'executor-site-prior')
    const prior = viewer.locator('[data-webui-widget-id="site-edition-prior"]')
    await prior.getByText('site:landing/rev-11', {exact: true}).waitFor({timeout: 12000})
    await prior.getByText('Live translation for your conference.', {exact: true}).waitFor()
    await prior.getByText('Make the request for a pilot visible.', {exact: true}).waitFor()
    await viewer.locator('[data-webui-widget-id="pm-next"]').waitFor({state: 'hidden'})
    assert.equal((await api('/fixture/decision-receipt')).projections.current.response_id, null)
    await selectResult(page, 'executor-site')
    await siteResult.getByText('site:landing/rev-12', {exact: true}).waitFor({timeout: 12000})
    await siteResult.getByText("Live captions in each guest's language. Request a pilot for one event.", {exact: true}).waitFor()
    await siteResult.getByText('Make the request for a pilot visible.', {exact: true}).waitFor()
    await viewer.locator('[data-webui-widget-id="pm-next"]').getByText('Which option should be applied?', {exact: true}).waitFor()
    await page.screenshot({path: path.join(output, 'pm-result-and-next-decision.png'), animations: 'disabled'})
    checks.push({check: 'result_collection_switches_exact_editions_and_exposes_only_the_matching_decision'})
  } else {
    await selectResult(page, 'executor-site')
    await siteResult.getByText('site:landing/rev-12',{exact:true}).waitFor({timeout:12000})
  }
  assert.equal(await buildTask.getAttribute('data-task-status'),'running')
  const failed=await api('/fixture/bound-operation/fail','POST')
  assert.equal(failed.status,'failed')
  await buildTask.and(page.locator('[data-task-status="failed"]')).waitFor({timeout:30000})
  assert.equal(await siteTask.getAttribute('data-task-status'),'completed')
  checks.push({check:'actual_two_owner_streams_survive_selection_and_independent_failure',failed:failed.operation_id,
    other:bound.operations["pm-site-operation"]})
  let composedPreview, exactPreview, previewRead, previewExpand
  if(boundPreview){
    if (pmRehearsal) await selectResult(page, 'executor-app')
    const port=bound.binding.bindings.find(binding=>binding.surface_ref==='surface:pm-preview-slot')
    exactPreview=port.owner_address.preview_address
    const previewPath='/api/node/yjs/webspaces/desktop/builder/preview-observation'
    previewRead=()=>api(previewPath+'?'+new URLSearchParams({node_id:'cw-preview-node',address:JSON.stringify(exactPreview)}))
    assert.deepEqual(await previewRead(),exactPreview)
    composedPreview=page.locator('[data-webui-widget-id="pm-preview-slot"]')
    await composedPreview.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const frame=composedPreview.locator('iframe')
    // The result region is independently scrollable. Scroll the outer
    // admitted Preview into view before operating inside its child.
    await frame.scrollIntoViewIfNeeded()
    const child=await (await frame.elementHandle()).contentFrame()
    await child.locator('[data-webui-widget-id="editions-inspection"]').waitFor({timeout:30000})
    const childState=await snapshot(child)
    assert.equal(childState.revision,'002');assert.equal(childState.scenario,'builder_reference')
    assert.equal(childState.fingerprint,'prototype_sha256_'+exactPreview.destination.expected_ui_digest.slice(7))
    await child.locator('[data-focus-ref="artifact-old-r1"]').first().click({timeout:15000})
    await child.locator('[data-webui-widget-id="editions-inspection"]').getByText('revision:old-r1',{exact:true}).waitFor({timeout:10000})
    assert.equal((await snapshot(page)).webspace,'desktop')
    assert.equal(await buildTask.getAttribute('data-task-status'),'failed')
    await page.screenshot({path:path.join(output,'pm-bound-exact-preview.png'),animations:'disabled'})
    checks.push({check:'automation_bound_exact_preview_coexists_with_independent_operation_ports',owner:exactPreview,child:childState})
    if(process.env.ADAOS_CW_EXPANDED_PREVIEW==='1'){
      previewExpand=composedPreview.getByRole('button',{name:/Expand Preview|Развернуть предпросмотр/i})
      const frameElement=await frame.elementHandle()
      const url=await frame.getAttribute('src')
      await previewExpand.focus()
      await previewExpand.press('Enter')
      await page.waitForFunction(()=>document.fullscreenElement?.matches('.preview')===true,null,{timeout:8000})
      await child.locator('[data-webui-widget-id="editions-inspection"]').getByText('revision:old-r1',{exact:true}).waitFor({timeout:12000})
      assert.equal(await frame.getAttribute('src'),url)
      assert.equal(await frameElement.evaluate(el=>el.isConnected),true)
      assert.equal((await snapshot(child)).fingerprint,childState.fingerprint)
      await page.screenshot({path:path.join(output,'pm-bound-expanded-preview.png'),animations:'disabled'})
      const restore=composedPreview.getByRole('button',{name:/Return to workspace|Вернуться в рабочую область/i})
      await restore.press('Enter')
      await page.waitForFunction(()=>!document.fullscreenElement,null,{timeout:8000})
      await page.waitForFunction(()=>document.activeElement?.classList.contains('expand'),null,{timeout:8000})
      assert.equal(await frame.getAttribute('src'),url)
      await child.locator('[data-webui-widget-id="editions-inspection"]').getByText('revision:old-r1',{exact:true}).waitFor({timeout:12000})
      assert.equal((await snapshot(page)).webspace,'desktop')
      checks.push({check:'expanded_preview_preserves_frame_identity_local_selection_and_focus',revision:childState.revision})
    }
  }
  if (pmRehearsal) await selectResult(page, 'executor-site')
  const widget=page.locator('[data-webui-widget-id="pm-next"]')
  const review=widget.getByRole('button',{name:/Review decision|Рассмотреть решение|Проверить решение/i})
  await review.waitFor({timeout:45000})
  assert.ok(proxyReads.some(row=>row.authority===runtime.host&&row.path===exactPath&&row.method==='GET'),
    'Derived PM port must use the actual scoped owner API')
  const draft=page.locator('[data-webui-widget-id="pm-dialogue"] textarea')
  await draft.fill('Unsent owner-review draft',{timeout:15000})
  await review.scrollIntoViewIfNeeded()
  await review.focus()
  await review.press('Enter',{timeout:15000})
  const panel=page.locator('.pending-actions-panel:visible').last()
  await panel.getByText('Which option should be applied?',{exact:true}).first().waitFor({timeout:20000})
  const close=panel.getByRole('button',{name:/Close|Закрыть/i})
  await close.focus()
  await close.press('Tab')
  assert.ok(await panel.evaluate(el=>el.contains(document.activeElement)),'Keyboard focus stays inside the canonical decision dialog')
  await close.focus()
  await close.press('Enter')
  await panel.waitFor({state:'hidden',timeout:15000})
  await page.waitForFunction(()=>document.activeElement?.closest('[data-webui-widget-id="pm-next"]')?.getAttribute('data-webui-widget-id')==='pm-next'
    &&document.activeElement?.tagName==='BUTTON',null,{timeout:8000})
  assert.equal(await draft.inputValue(),'Unsent owner-review draft')
  assert.equal(await siteTask.getAttribute('data-task-status'),'completed')
  await siteResult.getByText('site:landing/rev-12',{exact:true}).waitFor({timeout:10000})
  const dismissed=await api('/fixture/decision-receipt')
  assert.equal(dismissed.semantic_now,initial.semantic_now)
  assert.equal(dismissed.projections.current.response_id,null)
  checks.push({check:'canonical_decision_keyboard_focus_restore_without_owner_effect',draftRetained:true,
    selectionRetained:true,operationRetained:true})
  await review.press('Enter',{timeout:15000})
  await panel.getByText('Which option should be applied?',{exact:true}).first().waitFor({timeout:20000})
  const beforeSelection=await api('/fixture/decision-receipt')
  assert.equal(beforeSelection.semantic_now,initial.semantic_now);assert.equal(beforeSelection.revision,'001')
  assert.equal(beforeSelection.projections.current.response_id,null)
  await page.screenshot({path:path.join(output,'pm-bound-current-decision.png'),animations:'disabled'})
  checks.push({check:'actual_automation_bound_pm_port_and_exact_stale_denial',binding:bound,stale,
    owner:observed,sourceUnchanged:beforeSelection.semantic_now})
  await panel.getByRole('button',{name:/Inspect prior exact edition initially/i}).click({timeout:15000})
  let terminal
  for(let attempt=0;attempt<100;attempt++){
    terminal=await api('/fixture/decision-receipt')
    // The owner publishes its dispatch result before the final Interaction
    // projection/event has necessarily settled. Wait for both, not an
    // intermediate generation of the same legitimate effect.
    if(terminal.projections.current.dispatch_status==='succeeded'&&
      terminal.projections.current.interaction_status==='completed'&&terminal.dispatches.length===1)break
    await new Promise(resolve=>setTimeout(resolve,200))
  }
  assert.equal(terminal.projections.current.dispatch_status,'succeeded')
  assert.equal(terminal.projections.current.interaction_status,'completed')
  assert.equal(terminal.dispatches.length,1)
  assert.equal(terminal.projections.current.attempt_count,1)
  assert.equal(terminal.projections.current.actor_id,'user:cw-preview-owner')
  assert.equal(terminal.revision,'002')
  assert.equal(terminal.selection,'artifact-old-r1')
  assert.equal(terminal.only_local_selection_changed,true)
  assert.equal(terminal.projections.stale.response_id,null)
  const terminalObservation=await observe(owner.decision_address)
  assert.equal(terminalObservation.task.status,'completed');assert.equal(terminalObservation.next_action,null)
  await widget.locator('[data-task-status="completed"]').waitFor({timeout:35000})
  assert.equal(await review.count(),0)
  await page.screenshot({path:path.join(output,'pm-bound-settled-live.png'),animations:'disabled'})
  checks.push({check:'actual_bound_owner_choice_and_live_terminal_observation',terminal,observation:terminalObservation})
  if(boundPreview){
    if (pmRehearsal) await selectResult(page, 'executor-app')
    const before=await api('/fixture/receipts')
    if(previewExpand){
      await previewExpand.press('Enter')
      await page.waitForFunction(()=>document.fullscreenElement?.matches('.preview')===true,null,{timeout:8000})
    }
    const changed=await api('/fixture/preview-revoke','POST')
    assert.equal(changed.selected.revision,'003')
    const stalePreview=await previewRead()
    assert.notEqual(stalePreview.status,'ready');assert.equal(stalePreview.destination,undefined)
    await composedPreview.locator('[data-preview-status="stale"],[data-preview-status="denied"],[data-preview-status="unavailable"]').waitFor({timeout:26000})
    await composedPreview.locator('iframe').waitFor({state:'hidden',timeout:6000})
    if(previewExpand)await page.waitForFunction(()=>!document.fullscreenElement,null,{timeout:8000})
    assert.deepEqual((await api('/fixture/receipts')).current_rebuild_receipt,before.current_rebuild_receipt)
    await page.screenshot({path:path.join(output,'pm-bound-preview-revoked.png'),animations:'disabled'})
    checks.push({check:'bound_preview_refuses_independent_retarget_without_new_materialization',stale:stalePreview})
  }
  await context.close();active=undefined
  const compact=await openPage(390,844)
  if (pmRehearsal) await selectResult(compact.page, 'executor-site')
  const compactWidget=compact.page.locator('[data-webui-widget-id="pm-next"]')
  await compactWidget.locator('[data-task-status="completed"]').waitFor({timeout:35000})
  assert.equal(await compactWidget.getByRole('button',{name:/Review decision|Рассмотреть решение|Проверить решение/i}).count(),0)
  if(boundPreview){
    if (pmRehearsal) await selectResult(compact.page, 'executor-app')
    const slot=compact.page.locator('[data-webui-widget-id="pm-preview-slot"]')
    await slot.locator('[data-preview-status="stale"],[data-preview-status="denied"],[data-preview-status="unavailable"],[data-preview-status="not_selected"]').waitFor({timeout:20000})
    assert.equal(await slot.locator('iframe').count(),0)
  }
  assert.equal(await compact.page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+2),true)
  assert.deepEqual(await api('/fixture/decision-receipt'),terminal)
  await compact.page.screenshot({path:path.join(output,'pm-bound-settled-compact.png'),animations:'disabled'})
  checks.push({check:'reopened_compact_bound_pm_port_retains_terminal_owner_without_replay'})
  if (pmRehearsal) {
    await compact.page.locator('[data-region-peer="dialogue"]').click()
    const dialogue = compact.page.locator('[data-webui-widget-id="pm-dialogue"]')
    await dialogue.getByText(brief, {exact: true}).waitFor({timeout: 15000})
    assert.equal(await dialogue.getByText(brief, {exact: true}).count(), 1)
    checks.push({check: 'pm_rehearsal_reopens_the_same_brief_on_compact'})
  }
  await compact.context.close();active=undefined
}

async function installedDelivery(){
  const before=await api('/fixture/builder-delivery')
  let upgraded
  if(resumeInstalled){
    assert.equal(before.records.length,3,'Only resume an already completed upgrade and rollback observation')
    assert.equal(before.records[1].operation.status,'failed')
    assert.equal(before.records[1].operation.runtime_rollback.status,'completed')
    assert.equal(before.records[2].operation.status,'completed')
    upgraded={lock:before.current_lock}
    checks.push({check:'resume_exact_completed_installed_upgrade',lock:before.current_lock.lock_digest,
      release:slot(before.current_lock).release_digest})
  }else{
  const original=slot(before.current_lock)
  assert.equal(before.records.length,1);assert.ok(original.release_digest)
  const baseline=await openPage(1440,960)
  await baseline.page.locator('[data-webui-widget-id="design-workbench-header"]').waitFor({timeout:90000})
  const first=await snapshot(baseline.page)
  assert.equal(first.scenario,'builder');assert.equal(first.ready,true)
    // Later predecessors themselves support inline Preview. Rollback must
    // restore that exact prior presentation as well as its lock/files, not
    // be forced to resemble the first pre-Preview Builder package.
    const priorPreviewCount=await baseline.page.locator('[data-webui-widget-id="design-preview-inline"]').count()
    assert.ok(priorPreviewCount===0||priorPreviewCount===1)
  await baseline.page.screenshot({path:path.join(output,'builder-prior-installed.png'),animations:'disabled'})
  await baseline.context.close();active=undefined
  const refused=await api('/fixture/builder-delivery/failed-upgrade','POST')
  assert.equal(refused.operation.status,'failed');assert.equal(refused.operation.runtime_rollback.status,'completed')
  assert.equal(refused.lock.lock_digest,before.current_lock.lock_digest);assert.equal(slot(refused.lock).release_digest,original.release_digest)
  const restored=await openPage(1440,960)
  await restored.page.locator('[data-webui-widget-id="design-workbench-header"]').waitFor({timeout:90000})
    assert.equal(await restored.page.locator('[data-webui-widget-id="design-preview-inline"]').count(),priorPreviewCount)
  const restoredSnapshot=await snapshot(restored.page)
  assert.equal(restoredSnapshot.scenario,'builder');assert.equal(restoredSnapshot.ready,true)
  checks.push({check:'actual_prior_package_and_health_triggered_rollback',release:original.release_digest,
      lock:refused.lock.lock_digest,initial:first,restored:restoredSnapshot,priorPreviewCount,rollback:refused.operation.runtime_rollback})
  await restored.context.close();active=undefined
  upgraded=await api('/fixture/builder-delivery/upgrade','POST')
  assert.notEqual(slot(upgraded.lock).release_digest,original.release_digest)
  }
  const selected=slot(upgraded.lock)
  const owner=await toolRead('builder_sdk_control_skill:get_project',{object_type:'scenario',object_id:'builder_reference',webspace_id:'desktop'})
  assert.equal(owner.preview_inspection.status,'ready');assert.equal(owner.preview_inspection.destination.expected_revision,'002')
  const wide=await open(1440,960)
  const observed=await snapshot(wide.page)
  assert.equal(observed.layout,'workbench');assert.equal(observed.selection,'builder_reference')
  assert.equal(await wide.page.locator('[data-region-id="main"]').isVisible(),true)
  assert.equal(await wide.page.locator('[data-region-id="conversation"]').isVisible(),true)
  await wide.page.screenshot({path:path.join(output,'builder-current-basic.png'),animations:'disabled'})
  await chooseProfile(wide.page,'detailed')
  await wide.page.locator('[data-webui-widget-id="builder-runtime-revisions"]').waitFor({timeout:15000})
  await wide.page.screenshot({path:path.join(output,'builder-current-pro.png'),animations:'disabled'})
  await chooseProfile(wide.page,'basic')
  await wide.page.locator('[data-webui-widget-id="builder-runtime-revisions"]').waitFor({state:'hidden',timeout:15000})
  await wide.context.close();active=undefined
  const compact=await open(390,844)
    assert.equal(compact.expandedInstalled,true)
    const frameAddress=await compact.iframe.getAttribute('src')
    await compact.panel.locator('button.expand').click({timeout:15000})
    await compact.page.waitForFunction(()=>!document.fullscreenElement,null,{timeout:12000})
    assert.equal(await compact.iframe.getAttribute('src'),frameAddress)
    assert.equal((await snapshot(compact.child)).revision,'002')
    assert.equal(await compact.child.locator(`[data-focus-ref="${otherSelection}"]`).first().getAttribute('aria-pressed'),'true')
  console.log(JSON.stringify({check:'installed_compact_layout',snapshot:await snapshot(compact.page)}))
  await compact.page.locator('[data-region-peer="conversation"]').click({timeout:10000})
  const draft=compact.page.locator('[data-webui-widget-id="design-conversation-side-task"] textarea')
  await draft.fill('Unsent installed-workbench fixture draft',{timeout:15000})
  await compact.page.locator('[data-region-peer="main"]').click({timeout:10000})
  await compact.page.locator('[data-region-peer="conversation"]').click({timeout:10000})
  assert.equal(await draft.inputValue(),'Unsent installed-workbench fixture draft')
  await compact.page.screenshot({path:path.join(output,'builder-current-compact-dialogue.png'),animations:'disabled'})
  await compact.context.close();active=undefined
  checks.push({check:'actual_installed_builder_basic_pro_compact_and_owner_read',selection:selected.release_digest,lock:upgraded.lock.lock_digest,
    owner:owner.preview_inspection,materialization:observed,unsentDraft:true})
}
async function installedActivityDelivery(){
  const prior=await api('/fixture/builder-delivery')
  // Only the isolated fixture may be activated here. A retry observes its
  // already completed exact upgrade instead of submitting it twice.
  let current
  if(prior.records.length===1){
    current=await api('/fixture/builder-delivery/upgrade','POST')
    assert.equal(current.operation.status,'completed')
  }else{
    assert.equal(prior.records.at(-1).operation.status,'completed')
    current={lock:prior.current_lock}
  }
  const release=slot(current.lock).release_digest
  const work=()=>toolRead('builder_sdk_control_skill:get_workbench',{object_type:'scenario',object_id:'builder_reference',webspace_id:'desktop'})
  const before=await work()
  assert.equal(before.activity.schema,'adaos.ui.activity_observation.v1')
  assert.equal(before.activity.current_ref,'prototype')
  assert.equal(before.activity.moments.prototype.completed,false)
  assert.equal(before.activity.moments.build.disabled,true)
  if(contentAdoption){
    assert.equal(before.experience.subject_ref,before.activity.subject_ref)
    assert.equal(before.experience.generation,before.activity.generation)
    assert.equal(before.experience.materials.source_message_count,1)
    assert.equal(before.experience.first_result.length,3)
    assert.ok(before.experience.first_result[0].subtitle.includes('Можно добавить блюдо'))
  }
  const exact=await api('/fixture/receipts')
  assert.equal(exact.preview_target.revision,'002')
  const wide=await openPage(1440,960,{lang:'ru',theme:'dark'})
  const page=wide.page
  const step=id=>page.locator(`[data-webui-widget-id="activity-builder-steps"] [data-focus-ref="${id}"]`)
  await step('prototype').waitFor({timeout:90000})
  assert.equal(await step('prototype').getAttribute('aria-current'),'step')
  assert.equal(await step('prototype').getAttribute('aria-pressed'),'true')
  assert.equal(await step('build').isDisabled(),true)
  assert.equal(await step('prototype').locator('.step-caption').isVisible(),true)
  assert.equal(await step('prototype').locator('.step-status').isVisible(),true)
  await page.getByRole('heading',{name:'Рецепты и покупки',exact:true}).first().waitFor({timeout:15000})
  const companion=page.locator('[data-webui-widget-id="design-conversation-side-task"]')
  await companion.waitFor({timeout:15000})
  assert.equal(await companion.getByLabel('Conversation model',{exact:true}).isVisible(),false)
  await companion.getByText('Рецепты и покупки',{exact:true}).waitFor({timeout:15000})
  if(contentAdoption){
    await companion.getByText('Хочу планировать меню на неделю и получать один список покупок, чтобы не забывать продукты.',{exact:true}).waitFor({timeout:60000})
    await companion.getByText('Подготовил интерактивный вариант. Можно добавить блюдо и проверить общий список покупок — пока на тестовых данных.',{exact:true}).waitFor({timeout:60000})
    assert.equal(await companion.getByText('Загружаем переписку…',{exact:true}).isVisible(),false)
  }
  if(activityCopyAdoption)await page.getByText('Проверьте прототип «Рецепты и покупки», редакция 002, на выбранных данных. Убедитесь, что дизайн вам подходит.',{exact:true}).waitFor({timeout:15000})
  const geometry=await page.locator('ada-workspace-layout').first().evaluate(el=>{
    const result=el.querySelector('[data-region-id="main"]')?.getBoundingClientRect()
    const dialogue=el.querySelector('[data-region-id="conversation"]')?.getBoundingClientRect()
    return {result:result?.x,dialogue:dialogue?.x,bodyTop:result?.y,overflow:document.documentElement.scrollWidth-innerWidth}
  })
  assert.ok(geometry.dialogue<geometry.result&&geometry.overflow<=2)
  const panel=page.locator('[data-webui-widget-id="design-preview-inline"]')
  await panel.locator('[data-preview-status="ready"]').waitFor({timeout:90000})
  let frame=await (await panel.locator('iframe').elementHandle()).contentFrame()
  await frame.locator('[data-webui-widget-id="recipe-menu-cards"]').waitFor({timeout:40000})
  const child=await snapshot(frame)
  assert.equal(child.fingerprint,'prototype_sha256_'+exact.receipts.at(-1).observed.destination.expected_ui_digest.slice(7))
  assert.ok(child.ready)
  let defaultReferenceGeometry
  if(decisionAdoption){
    // Match the frozen reference before this witness deliberately changes
    // personal geometry. Historical inspection remains a local cursor.
    await page.setViewportSize({width:1405,height:1227})
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:30000})
    const messages=companion.locator('.messages')
    await messages.waitFor({timeout:15000})
    defaultReferenceGeometry=await messages.evaluate(el=>({historyHeight:el.clientHeight,historyContent:el.scrollHeight,
      historyScrollTop:el.scrollTop,previewHeight:document.querySelector('[data-webui-widget-id="design-preview-inline"] iframe').getBoundingClientRect().height,
      dialogueWidth:document.querySelector('[data-region-id="conversation"]').getBoundingClientRect().width}))
    assert.ok(defaultReferenceGeometry.historyHeight>=320&&defaultReferenceGeometry.historyContent<=defaultReferenceGeometry.historyHeight+2,
      'The two actual illustrative messages must fit in the enlarged reference-scale companion')
    assert.equal(Math.round(defaultReferenceGeometry.previewHeight),460)
    await page.screenshot({path:path.join(output,'builder-activity-prototype-reference-scale-default.png'),animations:'disabled'})
    await step('idea').click()
    await page.locator('[data-webui-widget-id="activity-builder-idea-facts"]:visible').waitFor({timeout:15000})
    await page.screenshot({path:path.join(output,'builder-activity-idea-reference-scale-default.png'),animations:'disabled'})
    await page.locator('[data-webui-widget-id="activity-builder-return-current"] [data-command-id="return"]').click()
    await page.setViewportSize({width:1440,height:960})
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:60000})
    frame=await (await panel.locator('iframe').elementHandle()).contentFrame()
    await frame.locator('[data-webui-widget-id="recipe-menu-cards"]').waitFor({timeout:20000})
    assert.equal((await snapshot(frame)).fingerprint,child.fingerprint)
    assert.deepEqual((await work()).activity,before.activity)
  }
  let resizedGeometry
  if(geometryAdoption){
    // Resize presentation only: exercise the real ready child and prove that
    // its mounted frame and local interaction survive both axes unchanged.
    const conversation=page.locator('ada-workspace-layout [data-region-id="conversation"]').first()
    const separator=page.locator('ada-workspace-layout .workspace-separator:enabled').first()
    const viewportGrip=panel.locator('.preview-resize')
    await viewportGrip.waitFor({timeout:15000})
    await separator.waitFor({timeout:15000})
    const beforeWidth=Math.round((await conversation.boundingBox()).width)
    const beforeHeight=Math.round((await panel.locator('iframe').boundingBox()).height)
    const tickets=async()=>{
      const {items}=await api('/api/development-tickets?source=surface_size_controls')
      return items
    }
    const preferences=async()=>(await api('/api/personalization/current-user/preferences')).preferences
    if(geometryTicket)assert.deepEqual(await tickets(),[])
    const exactFrame=frame
    await frame.locator('[data-webui-widget-id="recipe-add"] [data-command-id="add"]').click({timeout:15000})
    await frame.getByText('Салат с огурцом',{exact:true}).waitFor({timeout:10000})
    const start=await separator.boundingBox()
    await page.mouse.move(start.x+start.width/2,start.y+Math.min(start.height/2,100))
    await page.mouse.down();await page.mouse.move(start.x+start.width/2+100,start.y+Math.min(start.height/2,100),{steps:8});await page.mouse.up()
    const width=Math.round((await conversation.boundingBox()).width)
    assert.ok(width>=beforeWidth+80,`Horizontal pane must grow: ${beforeWidth} -> ${width}`)
    const saveShared=async(withTicket=false)=>{
      const controls=page.locator('.geometry-controls:visible').first()
      await controls.waitFor({timeout:15000})
      const select=controls.locator('select')
      assert.equal(await select.count(),2)
      await select.nth(0).selectOption('all');await select.nth(1).selectOption('all')
      const ticket=controls.locator('input[type=checkbox]')
      await ticket.waitFor({timeout:10000});assert.equal(await ticket.isChecked(),false)
      if(withTicket)await ticket.check()
      const ticketResponse=withTicket?page.waitForResponse(item=>new URL(item.url()).pathname==='/api/development-tickets'&&
        item.request().method()==='POST',{timeout:15000}):null
      // Saving a scoped preference is not an implicit ticket.
      const save=controls.locator('.geometry-scope button').first()
      await save.waitFor({state:'visible',timeout:15000})
      await save.click({timeout:15000})
      const reply=ticketResponse?await ticketResponse:null
      if(reply)assert.equal(reply.status(),201)
      await controls.locator('.geometry-feedback button').waitFor({timeout:15000})
      await controls.locator('.geometry-feedback button').click()
      return reply?await reply.json():null
    }
    await saveShared()
    if(geometryTicket)assert.deepEqual(await tickets(),[])
    await viewportGrip.press('Shift+ArrowUp')
    if(geometryTicket){
      const saved=await preferences(),temp=Math.round((await panel.locator('iframe').boundingBox()).height)
      const scope=page.locator('.geometry-controls:visible .geometry-scope').first()
      await scope.locator('select').nth(0).selectOption('all');await scope.locator('select').nth(1).selectOption('all')
      const consent=scope.locator('input[type=checkbox]')
      await consent.check()
      await viewportGrip.press('ArrowDown');await viewportGrip.press('ArrowUp')
      assert.equal(await consent.isChecked(),false,'A new size edit must invalidate earlier ticket consent')
      await consent.check()
      await scope.locator('button').nth(1).click()
      assert.equal(Math.round((await panel.locator('iframe').boundingBox()).height),temp)
      assert.deepEqual(await preferences(),saved);assert.deepEqual(await tickets(),[])
    }
    await viewportGrip.press('Shift+ArrowUp')
    const height=Math.round((await panel.locator('iframe').boundingBox()).height)
    assert.ok(height<=beforeHeight-80&&height>=280,`Vertical viewport must shrink: ${beforeHeight} -> ${height}`)
    let ticketProof
    const first=await saveShared(geometryTicket)
    if(geometryTicket){
      assert.equal(first.ticket_duplicate,false)
      const saved=first.ticket
      assert.equal(saved.component_ref,'widget:design-preview-inline')
      assert.equal(saved.kind,'feedback');assert.equal(saved.status,'proposed')
      assert.equal(saved.target_scope.scenario_id,'builder');assert.equal(saved.target_scope.webspace_id,'desktop')
      assert.deepEqual(saved.metadata.requested_size,{axis:'height',extent_px:height})
      assert.deepEqual(saved.metadata.requested_scope,{devices:'all',desktops:'all',scenario:'builder'})
      assert.equal(saved.metadata.surface.ref,saved.component_ref);assert.ok(saved.metadata.surface.page)
      assert.equal((await tickets()).length,1)
      await viewportGrip.press('Shift+ArrowDown');await viewportGrip.press('Shift+ArrowUp')
      assert.equal(Math.round((await panel.locator('iframe').boundingBox()).height),height)
      const repeated=await saveShared(true)
      assert.equal(repeated.ticket_duplicate,true);assert.equal(repeated.ticket.ticket_id,saved.ticket_id)
      const persisted=await tickets();assert.equal(persisted.length,1);assert.equal(persisted[0].ticket_id,saved.ticket_id)
      assert.equal(persisted[0].occurrence_count,2)
      ticketProof={ticketId:saved.ticket_id,target:saved.target_scope,surface:saved.metadata.surface,
        extent:saved.metadata.requested_size,status:saved.status,ordinarySaveWithoutTicket:true,temporaryWithoutTicket:true,
        newEditNeedsConsent:true,repeatedSameTicket:true,isolatedOnly:true}
    }
    assert.equal(await (await panel.locator('iframe').elementHandle()).contentFrame(),exactFrame)
    await exactFrame.getByText('Салат с огурцом',{exact:true}).waitFor({timeout:10000})
    const prefs=await preferences()
    const rules=Object.entries(prefs).filter(([key])=>key.startsWith('ui.surface_size.v1:')).map(([,value])=>value)
    assert.ok(rules.some(rule=>rule.id==='conversation'&&rule.axis==='width'&&rule.extentPx===width&&rule.webspace==='*'))
    assert.ok(rules.some(rule=>rule.id==='design-preview-inline'&&rule.axis==='height'&&rule.extentPx===height&&rule.webspace==='*'))
    assert.deepEqual((await work()).activity,before.activity)
    assert.deepEqual((await api('/fixture/receipts')).preview_target,exact.preview_target)
    await page.screenshot({path:path.join(output,'builder-activity-resized-workspace.png'),animations:'disabled'})
    // Passive capacity changes do not write the clamped geometry.
    await page.setViewportSize({width:740,height:400})
    await page.setViewportSize({width:1440,height:960})
    await page.waitForFunction(expected=>Math.abs(document.querySelector('ada-workspace-layout [data-region-id="conversation"]').getBoundingClientRect().width-expected)<2,width)
    assert.deepEqual((await api('/api/personalization/current-user/preferences')).preferences,prefs)
    resizedGeometry={beforeWidth,width,beforeHeight,height,exactFramePreserved:true,localInteractionPreserved:true,
      passiveClampUnchanged:true,...(ticketProof?{ticket:ticketProof}:{})}
  }
  await page.screenshot({path:path.join(output,'builder-activity-prototype-wide.png'),animations:'disabled'})
  await page.setViewportSize({width:1405,height:1227})
  await page.screenshot({path:path.join(output,'builder-activity-prototype-reference-scale.png'),animations:'disabled'})
  // The same exact owner/navigation source adapts by container capacity:
  // captions disappear first; then the stable inspection moves to a select.
  await page.setViewportSize({width:975,height:960})
  await step('prototype').waitFor({timeout:15000})
  assert.equal(await step('prototype').locator('.step-caption').isVisible(),false)
  assert.equal(await step('prototype').locator('.step-status').isVisible(),true)
  await page.screenshot({path:path.join(output,'builder-activity-steps-medium.png'),animations:'disabled'})
  await page.setViewportSize({width:740,height:960})
  const narrow=page.locator('[data-webui-widget-id="activity-builder-steps"] .steps-selector')
  await narrow.waitFor({timeout:15000})
  assert.equal(await narrow.inputValue(),'prototype')
  await page.locator('[data-webui-widget-id="activity-builder-steps"] .step-selected-summary').filter({hasText:'Редакция для согласования'}).waitFor({timeout:15000})
  await page.screenshot({path:path.join(output,'builder-activity-steps-narrow.png'),animations:'disabled'})
  await page.setViewportSize({width:1440,height:960})
  await page.locator('[data-webui-widget-id="activity-builder-decision"]').scrollIntoViewIfNeeded()
  await page.screenshot({path:path.join(output,'builder-activity-decision-wide.png'),animations:'disabled'})
  await step('idea').click()
  await page.locator('[data-webui-widget-id="activity-builder-idea-card"]:visible').waitFor({timeout:15000})
  if(contentAdoption){
    const facts=page.locator('[data-webui-widget-id="activity-builder-idea-facts"] .details-card--fields')
    await facts.getByText('Для кого',{exact:true}).waitFor({timeout:15000})
    await facts.getByText('Отдельно не указано',{exact:true}).waitFor({timeout:15000})
    const rows=page.locator('[data-webui-widget-id="activity-builder-idea-requirements"] .summary-row')
    assert.equal(await rows.count(),3)
    assert.ok((await rows.first().innerText()).includes('Можно добавить блюдо и увидеть его в меню.'))
    assert.ok((await rows.first().innerText()).includes('В плане'))
    assert.equal(await rows.locator('button, [role="button"], input').count(),0)
    await page.locator('[data-webui-widget-id="activity-builder-materials-card"]:visible').waitFor({timeout:15000})
  }
  assert.equal(await step('prototype').getAttribute('aria-current'),'step')
  assert.equal(await step('idea').getAttribute('aria-pressed'),'true')
  assert.equal(await page.locator('[data-webui-widget-id="activity-builder-decision"]').isVisible(),false)
  await page.screenshot({path:path.join(output,'builder-activity-idea-wide.png'),animations:'disabled'})
  if(contentAdoption){
    await page.setViewportSize({width:1405,height:1227})
    await page.screenshot({path:path.join(output,'builder-activity-idea-reference-scale.png'),animations:'disabled'})
    await page.setViewportSize({width:1440,height:960})
  }
  assert.deepEqual((await work()).activity,before.activity)
  await page.locator('[data-webui-widget-id="activity-builder-return-current"] [data-command-id="return"]').click()
  await panel.locator('[data-preview-status="ready"]').waitFor({timeout:60000})
  frame=await (await panel.locator('iframe').elementHandle()).contentFrame()
  await frame.locator('[data-webui-widget-id="recipe-add"] [data-command-id="add"]').click({timeout:20000})
  await frame.getByText('Салат с огурцом',{exact:true}).waitFor({timeout:10000})
  await frame.locator('[data-webui-widget-id="recipe-sections"] [data-command-id="shopping"]').click()
  await frame.getByText('Огурцы · 2 шт.',{exact:true}).waitFor({timeout:10000})
  await page.screenshot({path:path.join(output,'builder-activity-test-shopping-wide.png'),animations:'disabled'})
  await page.locator('[data-webui-widget-id="activity-builder-mode"] [data-command-id="detailed"]').click()
  await page.locator('[data-webui-widget-id="builder-runtime-revisions"]:visible').waitFor({timeout:15000})
  await companion.getByLabel('Conversation model',{exact:true}).waitFor({timeout:15000})
  await page.screenshot({path:path.join(output,'builder-activity-pro-wide.png'),animations:'disabled'})
  await page.locator('[data-webui-widget-id="activity-builder-mode"] [data-command-id="basic"]').click()
  await step('prototype').waitFor({timeout:15000})
  assert.equal(await step('prototype').getAttribute('aria-current'),'step')
  assert.equal(await companion.getByLabel('Conversation model',{exact:true}).isVisible(),false)
  assert.deepEqual((await work()).activity,before.activity)
  await wide.context.close();active=undefined

  const compact=await openPage(390,844,{lang:'ru',theme:'dark'})
  const compactSteps=compact.page.locator('[data-webui-widget-id="activity-builder-steps"] .steps-selector')
  await compactSteps.waitFor({timeout:90000})
  assert.equal(await compactSteps.inputValue(),'prototype')
  assert.equal(await compactSteps.locator('option[data-step-current=true]').getAttribute('value'),'prototype')
  assert.equal(await compactSteps.locator('option[value=build]').isDisabled(),true)
  const compactStatus=compact.page.locator('[data-webui-widget-id="activity-builder-steps"] .step-selected-summary')
  assert.ok((await compactStatus.innerText()).includes('Редакция для согласования'))
  await compactSteps.selectOption('idea')
  await compact.page.locator('[data-webui-widget-id="activity-builder-idea-card"]:visible').waitFor({timeout:15000})
  assert.equal(await compactSteps.locator('option[data-step-current=true]').getAttribute('value'),'prototype')
  assert.ok((await compactStatus.innerText()).includes('Замысел зафиксирован'))
  await compact.page.locator('[data-webui-widget-id="activity-builder-steps"] .step-current-summary').filter({hasText:'Прототип'}).waitFor({timeout:15000})
  await compact.page.screenshot({path:path.join(output,'builder-activity-steps-inspected-390.png'),animations:'disabled'})
  await compactSteps.selectOption('prototype')
  await compact.page.locator('[data-webui-widget-id="activity-builder-moment-prototype"]:visible').waitFor({timeout:15000})
  await compact.page.locator('[data-region-peer="conversation"]').waitFor({timeout:15000})
  const controls=await compact.page.locator('[data-webui-widget-id="activity-builder-goal"] header.group-header > ada-page-widget-host').evaluateAll(nodes=>nodes.map(node=>node.getBoundingClientRect().width))
  if(activityCopyAdoption)assert.ok(controls.length>=3&&controls.every(width=>width>=149),'Compact page header controls have readable widths')
  await compact.page.locator('[data-webui-widget-id="design-preview-inline"] [data-preview-status="ready"]').waitFor({timeout:90000})
  await compact.page.screenshot({path:path.join(output,'builder-activity-prototype-390.png'),animations:'disabled'})
  await compact.page.locator('[data-region-peer="conversation"]').click()
  const draft=compact.page.locator('[data-webui-widget-id="design-conversation-side-task"] textarea')
  await draft.fill('Неотправленное уточнение (изолированный образец)',{timeout:20000})
  await compact.page.locator('[data-region-peer="main"]').click()
  await compact.page.locator('[data-region-peer="conversation"]').click()
  assert.equal(await draft.inputValue(),'Неотправленное уточнение (изолированный образец)')
  await compact.page.screenshot({path:path.join(output,'builder-activity-dialogue-390.png'),animations:'disabled'})
  assert.deepEqual((await work()).activity,before.activity)
  const after=await api('/fixture/receipts')
  assert.deepEqual(after.preview_target,exact.preview_target)
  assert.equal(after.receipts.length,exact.receipts.length)
  await compact.context.close();active=undefined
  if(geometryAdoption){
    const reopened=await openPage(1440,960,{lang:'ru',theme:'dark'})
    await reopened.page.locator('[data-webui-widget-id="design-preview-inline"] [data-preview-status="ready"]').waitFor({timeout:90000})
    await reopened.page.waitForFunction(expected=>{
      const conversation=document.querySelector('ada-workspace-layout [data-region-id="conversation"]')
      const preview=document.querySelector('[data-webui-widget-id="design-preview-inline"] iframe')
      return !!conversation&&!!preview&&Math.abs(conversation.getBoundingClientRect().width-expected.width)<2&&Math.abs(preview.getBoundingClientRect().height-expected.height)<2
    },resizedGeometry,{timeout:15000})
    await reopened.page.screenshot({path:path.join(output,'builder-activity-resized-restored.png'),animations:'disabled'})
    resizedGeometry.restoredNewContext=true
    assert.deepEqual((await work()).activity,before.activity)
    await reopened.context.close();active=undefined
  }
  checks.push({check:'actual_installed_source_activity_owner_and_local_recipe_preview',release,geometry,
    exactPreview:exact.receipts.at(-1).observed.destination,child,ownerBefore:before.activity,
    ownerGenerationUnchanged:true,localRecipeInteractions:true,unsentDraft:true,typedCopyFromExistingState:activityCopyAdoption,
    adaptiveDisclosure:{annotatedWidth:1440,captionlessWidth:975,selectorWidths:[740,390],
      statusReadable:true,inspectedCurrentIndependent:true,futureDisabled:true},
    ...(geometryAdoption?{resizedGeometry}:{}),
    ...(decisionAdoption?{defaultReferenceGeometry}:{}),
    compactHeaderControlWidths:controls,realHumanAcceptance:false})
  if(contentAdoption){
    const stages=[]
    const decisions=[]
    for(const target of ['build','failure','verification','release']){
      const observed=await work()
      const recorded=await api('/fixture/activity-stage/'+target,'POST',{expected_generation:observed.activity.generation,
        observed_ui_digest:exact.receipts.at(-1).observed.destination.expected_ui_digest})
      assert.equal(recorded.synthetic_owner_records,true)
      assert.equal(recorded.actual_worker_execution,false)
      assert.equal(recorded.publication,false)
      const result=await work()
      assert.deepEqual(result.activity,recorded.activity)
      const opened=await openPage(1440,960,{lang:'ru',theme:'dark'})
      const currentStep=opened.page.locator(`[data-webui-widget-id="activity-builder-steps"] [data-focus-ref="${recorded.activity.current_ref}"]`)
      await currentStep.waitFor({timeout:90000})
      assert.equal(await currentStep.getAttribute('aria-current'),'step')
      const by=id=>opened.page.locator(`[data-webui-widget-id="${id}"]:visible`)
      if(target==='build'||target==='failure'){
        await by('activity-builder-build-plan').waitFor({timeout:20000})
        await by('activity-builder-design-basis').getByText('Дизайн принят',{exact:true}).waitFor({timeout:15000})
        await by('activity-builder-creation-status').getByText(recorded.activity.moments.build.status_label_i18n.translations.ru,{exact:true}).waitFor({timeout:15000})
        if(target==='failure')assert.equal(recorded.activity.moments.build.status,'failed')
        if(decisionAdoption){
          const criteria=by('activity-builder-implementation-items')
          assert.ok((await criteria.innerText()).includes('Закрыто в прототипе'))
          assert.equal(recorded.activity.moments.idea.completed,true)
          const currentRecovery=target==='failure'&&recoveryAdoption
          const primary=currentRecovery
            ?by('activity-builder-recovery-actions').locator('[data-command-id="review"]')
            :by('design-primary-actions').locator('[data-command-id="implement"]')
          await primary.waitFor({timeout:15000})
          assert.equal(await primary.getAttribute('data-command-tone'),'primary')
          if(currentRecovery){
            assert.match(await primary.innerText(),/Посмотреть, как продолжить/)
            assert.equal(await by('design-primary-actions').locator('[data-command-id="implement"]').count(),0)
          }
        }
      }else if(target==='verification'){
        await by('activity-builder-trial-card').waitFor({timeout:20000})
        await by('activity-builder-trial-criteria').getByText('Можно добавить блюдо и увидеть его в меню.',{exact:true}).waitFor({timeout:15000})
        assert.equal(await by('activity-builder-trial-criteria').locator('.summary-badge').count(),0)
        assert.equal(recorded.activity.moments.try.completed,false)
      }else{
        await by('activity-builder-release-state').waitFor({timeout:20000})
        assert.equal(result.experience.trial.version,'0.1.0')
        assert.equal(recorded.activity.moments.release.completed,false)
        if(decisionAdoption){
          const actions=by('design-primary-actions')
          const publication=actions.locator('[data-command-id="publication"]')
          const recovery=actions.locator('[data-command-id="implement"]')
          await publication.waitFor({timeout:15000});await recovery.waitFor({timeout:15000})
          assert.equal(await publication.getAttribute('data-command-tone'),'primary')
          assert.equal(await recovery.getAttribute('data-command-tone'),'secondary')
          const metrics=await actions.locator('.auto-overflow--complete .auto-overflow__button span').evaluateAll(rows=>rows.map(el=>({
            label:el.textContent,whiteSpace:getComputedStyle(el).whiteSpace,width:el.clientWidth,content:el.scrollWidth})))
          assert.ok(metrics.length>=2&&metrics.every(row=>row.whiteSpace==='normal'&&row.content<=row.width+1))
          decisions.push({moment:'release',publicationPrimary:true,recoverySecondary:true,completeLabels:metrics})
        }
      }
      // An unregistered synthetic target must not be represented as installed
      // even when its separate workflow holds an accepted trial record.
      if(target==='verification'||target==='release'){
        await by('activity-builder-edition-observation').getByText('Приложение ещё не зарегистрировано',{exact:true}).waitFor({timeout:30000})
        assert.equal(await by('activity-builder-public-channels').count(),0)
      }
      await opened.page.screenshot({path:path.join(output,`builder-activity-owner-${target}.png`),animations:'disabled'})
      await opened.context.close();active=undefined
      stages.push(recorded)
    }
    checks.push({check:'actual_installed_activity_decision_content_and_owner_history',release,
      historyFromConversationStore:true,ideaCriteriaReadable:true,scopeMatched:true,stages,
      ...(decisionAdoption?{decisionPresentation:decisions,agreementPreservedThroughFailure:true}:{}),
      applicationLifecycleSeparate:true,realHumanAcceptance:false,actualWorkerExecution:false,publicPublication:false})
  }
}
async function nativeActivityDelivery(){
  for(const width of [1440,390]){
    const {context,page}=await openPage(width,width===1440?960:844,{lang:'ru',theme:'dark'})
    const panel=page.locator('[data-webui-widget-id="host-preview"]')
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const iframe=panel.locator('iframe')
    const child=await (await iframe.elementHandle()).contentFrame()
    const builder=nativeCase==='builder'
    const root=builder?'activity-create-app':'activity-first-user'
    const widget=id=>child.locator(`[data-webui-widget-id="${id}"]`)
    const mode=id=>widget('workspace-mode-switcher').locator(`[data-command-id="${id}"]`)
    const peer=id=>child.locator(`[data-region-peer="${id}"]`)
    const chat=widget(nativeCase+'-dialogue').locator('textarea')
    const receipt=await api('/fixture/receipts')
    const exact=receipt.receipts.at(-1).observed.destination
    await widget(root+'-goal').waitFor({timeout:30000})
    const observed=await snapshot(child)
    assert.equal(observed.scenario,targetScenario)
    assert.equal(observed.revision,'001')
    assert.equal(observed.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
    const geometry=await child.evaluate(()=>{
      const dialogue=document.querySelector('[data-region-id="dialogue"]')?.getBoundingClientRect()
      const result=document.querySelector('[data-region-id="result"]')?.getBoundingClientRect()
      return {width:innerWidth,overflow:document.documentElement.scrollWidth-innerWidth,dialogue:dialogue?.x,result:result?.x}
    })
    assert.ok(geometry.overflow<=2)
    if(width===1440)assert.ok(geometry.dialogue<geometry.result)
    if(await peer('result').isVisible())await peer('result').click()
    if(builder){
      const step=id=>widget(root+'-steps').locator(`[data-focus-ref="${id}"]`)
      const selector=widget(root+'-steps').locator('.steps-selector')
      const compact=width===390
      if(compact){
        await selector.waitFor({timeout:15000})
        assert.equal(await selector.inputValue(),'prototype')
        assert.equal(await selector.locator('option[data-step-current=true]').getAttribute('value'),'prototype')
        assert.equal(await selector.locator('option[value=build]').isDisabled(),true)
      }else{
        await step('prototype').waitFor({timeout:15000})
        assert.equal(await step('prototype').getAttribute('aria-current'),'step')
        assert.equal(await step('build').isDisabled(),true)
      }
      if(activityNativeCopy)await widget(root+'-prototype-heading')
        .getByText('Проверьте: Меню на неделю, Список покупок. Это прототип на тестовых данных.',{exact:true}).waitFor({timeout:15000})
      if(activityNativeCopy){
        if(!compact)await step('prototype').getByText('Прототип',{exact:true}).waitFor({timeout:15000})
        await widget('sample-menu').getByText('Рис с овощами',{exact:true}).waitFor({timeout:15000})
      }
      await widget('sample-menu').locator('[data-focus-ref="rice"]').click()
      await widget('sample-menu-inspection').getByText('sample:meal:rice',{exact:true}).waitFor({timeout:15000})
      await page.screenshot({path:path.join(output,`native-activity-${nativeCase}-prototype-${width}.png`),animations:'disabled'})
      if(compact)await selector.selectOption('idea')
      else await step('idea').click()
      await widget(root+'-idea-focal').waitFor({timeout:15000})
      if(compact){
        assert.equal(await selector.locator('option[data-step-current=true]').getAttribute('value'),'prototype')
        assert.equal(await selector.inputValue(),'idea')
      }else{
        assert.equal(await step('prototype').getAttribute('aria-current'),'step')
        assert.equal(await step('idea').getAttribute('aria-pressed'),'true')
      }
      assert.equal(await widget(root+'-prototype-decision').isVisible(),false)
      await page.screenshot({path:path.join(output,`native-activity-${nativeCase}-idea-${width}.png`),animations:'disabled'})
      await widget(root+'-idea-return').locator('[data-command-id="return"]').click()
      await widget(root+'-prototype-decision').waitFor({timeout:15000})
    }else{
      await widget(root+'-launch-heading').getByText('Соберите результат для запуска',{exact:true}).waitFor({timeout:15000})
      assert.equal(await widget('pm-operation').locator('[data-task-id="operation-build-9"]').getAttribute('data-task-status'),'running')
      assert.equal(await widget('pm-site-operation').locator('[data-task-id="operation-site-12"]').getAttribute('data-task-status'),'completed')
      assert.equal(await widget('pm-next').locator('[data-task-id="external-acceptance-unbound"]').getAttribute('data-task-status'),'unknown')
      await widget('executors').locator('[data-focus-ref="executor-site"]').click()
      await widget('executors-inspection').getByText('site:landing/rev-12',{exact:true}).waitFor({timeout:15000})
      assert.equal(await widget('executors').locator('[data-focus-ref="executor-app"]').getAttribute('aria-current'),'step')
      assert.equal(await widget('pm-operation').locator('[data-task-id="operation-build-9"]').getAttribute('data-task-status'),'running')
      await page.screenshot({path:path.join(output,`native-activity-${nativeCase}-focus-${width}.png`),animations:'disabled'})
    }
    if(await peer('dialogue').isVisible())await peer('dialogue').click()
    if(activityNativeCopy)await widget('builder-dialogue')
      .getByText('Хочу планировать семейное меню на неделю и иметь один список покупок.',{exact:true}).waitFor({timeout:15000})
    await chat.fill('Неотправленное уточнение (образец)',{timeout:15000})
    await mode(builder?'pro':'presentation').click()
    if(builder){
      await widget('preview-slot').waitFor({state:'attached',timeout:15000})
      assert.equal(await widget('preview-slot').locator('iframe').count(),0)
    }else{
      await widget('pm-goal').waitFor({state:'attached',timeout:15000})
    }
    await mode(builder?'basic':'work').click()
    if(await peer('dialogue').isVisible())await peer('dialogue').click()
    assert.equal(await chat.inputValue({timeout:15000}),'Неотправленное уточнение (образец)')
    assert.deepEqual((await api('/fixture/receipts')).preview_target,receipt.preview_target)
    checks.push({check:'actual_model_activity_source_in_exact_isolated_preview',case:nativeCase,width,geometry,typedCopy:activityNativeCopy,
      owner:exact,inspectedSource:observed,unsentDraft:true,humanAcceptance:false})
    await context.close();active=undefined
  }
}
async function proposedNativeActivityDelivery(){
  const proof=await api('/fixture/native-activity-proof')
  assert.ok(['activity-observation-v1','activity-observation-v2','activity-observation-v3'].includes(proof.authoring_profile))
  if(nativeCase==='builder_fields')assert.equal(proof.authoring_profile,'activity-observation-v3')
  assert.equal(proof.human_acceptance,false)
  const root='activity-'+proof.activity_id
  const recordById=id=>Object.values(proof.records).find(row=>row.id===id)
  for(const width of [1440,390]){
    const compact=width===390,lang=compact?'ru':'en'
    const {context,page}=await openPage(width,compact?844:960,{lang,theme:compact?'dark':'light'})
    const panel=page.locator('[data-webui-widget-id="host-preview"]')
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const iframe=panel.locator('iframe'),child=await (await iframe.elementHandle()).contentFrame()
    const widget=id=>child.locator(`[data-webui-widget-id="${id}"]`)
    const peer=id=>child.locator(`[data-region-peer="${id}"]`)
    const mode=id=>widget('workspace-mode-switcher').locator(`[data-command-id="${id}"]`)
    const receipt=await api('/fixture/receipts'),exact=receipt.receipts.at(-1).observed.destination
    if(authorityNative){
      assert.deepEqual(receipt.authority_publication,proof.authority_publication)
      assert.equal(proof.authority_publication.materialized_ui_digest,exact.expected_ui_digest)
      assert.equal(proof.authority_publication.revision,exact.expected_revision)
    }
    await widget(root+'-goal').waitFor({timeout:30000})
    const before=await snapshot(child)
    assert.equal(before.scenario,targetScenario)
    assert.equal(before.revision,'001')
    assert.equal(before.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
    assert.ok(await child.evaluate(()=>document.documentElement.scrollWidth-innerWidth<=2))
    if(await peer('result').isVisible())await peer('result').click()
    const record=recordById(proof.followup),initial=recordById(proof.initial)
    const inspect=id=>widget(proof.inspection).locator(`[data-focus-ref="${id}"]`)
    const selectedEvidence=async row=>{
      const details=widget(proof.inspection+'-inspection')
      await details.getByText(row.title[lang],{exact:true}).waitFor({timeout:15000})
      if(row.reference)await details.getByText(row.reference,{exact:true}).waitFor({timeout:15000})
      if(row.evidence)await details.getByText(row.evidence[lang],{exact:true}).waitFor({timeout:15000})
    }
    const operations=async()=>{
      for(const task of [...proof.operation_observations,...(proof.unbound?[proof.unbound]:[])]){
        const locator=widget(task.surface_id).locator(`[data-task-id="${task.id}"]`)
        await locator.waitFor({timeout:15000})
        assert.equal(await locator.getAttribute('data-task-status'),task.status)
      }
    }
    const contextual=proof.copy_witness
    const value=typeof contextual.value==='object'?contextual.value[lang]:String(contextual.value)
    if(contextual.moment_ref===proof.current_moment||contextual.moment_ref===null)
      await widget(contextual.moment_ref?root+'-'+contextual.moment_ref+(contextual.path.includes('.decision.')?'-decision':'-heading'):root+'-goal')
        .getByText(new RegExp(value.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),'i')).first().waitFor({timeout:15000})
    await selectedEvidence(initial)
    for(const row of Object.values(proof.records)){
      const item=inspect(row.id)
      assert.equal(await item.getAttribute('aria-current'),row.current?'step':null)
      // Ionic's ion-item delegates disabled semantics to its native shadow
      // button. Playwright's host isDisabled does not always traverse that
      // custom element; inspect the actual eligibility property/ARIA/native
      // element and the guard, not just its grey styling.
      const eligibility=await item.evaluate(el=>({tag:el.tagName,disabled:el.disabled===true,
        aria:el.getAttribute('aria-disabled'),nativeDisabled:el.shadowRoot?.querySelector('button')?.disabled===true,
        tabIndex:el.getAttribute('tabindex')}))
      assert.equal(eligibility.disabled||eligibility.aria==='true'||eligibility.nativeDisabled,!row.eligible,JSON.stringify(eligibility))
      if(!row.eligible){
        await item.dispatchEvent('click')
        await selectedEvidence(initial)
      }
    }
    await operations()
    await inspect(record.id).click()
    await selectedEvidence(record)
    assert.equal(await inspect(initial.id).getAttribute('aria-current'),initial.current?'step':null)
    await operations()
    await page.screenshot({path:path.join(output,`raw-native-${nativeCase}-result-${width}.png`),animations:'disabled'})
    if(proof.activity_kind==='journey'){
      const history=proof.moments.find(row=>row.eligible&&row.id!==proof.current_moment)
      const future=proof.moments.find(row=>!row.eligible)
      const step=id=>widget(root+'-steps').locator(`[data-focus-ref="${id}"]`)
      const selector=widget(root+'-steps').locator('.steps-selector')
      if(compact){
        await selector.waitFor({timeout:15000});assert.equal(await selector.inputValue(),proof.current_moment)
        assert.equal(await selector.locator('option[data-step-current=true]').getAttribute('value'),proof.current_moment)
        assert.equal(await selector.locator(`option[value="${future.id}"]`).isDisabled(),true)
        await selector.selectOption(history.id)
      }else{
        assert.equal(await step(proof.current_moment).getAttribute('aria-current'),'step')
        assert.equal(await step(future.id).isDisabled(),true);await step(history.id).click()
      }
      await widget(root+'-'+history.id+'-focal').waitFor({timeout:15000})
      if(proof.information&&history.id===proof.information.moment){
        const info=widget(proof.information.fields),rows=widget(proof.information.summary+'-summary')
        await info.locator('.details-card--fields').waitFor({timeout:15000})
        for(const field of proof.information.values){
          await info.getByText(field.label[lang],{exact:true}).waitFor({timeout:15000})
          const value=typeof field.value==='object'&&field.value!==null?field.value[lang]:String(field.value)
          await info.getByText(value,{exact:true}).waitFor({timeout:15000})
        }
        assert.equal(await rows.locator('.summary-row').count(),3)
        assert.equal(await rows.locator('button,input,[role="button"]').count(),0)
        assert.equal(await rows.locator('.summary-badge').count(),0)
      }
      assert.equal(await widget(root+'-'+proof.current_moment+'-decision').isVisible(),false)
      if(compact)assert.equal(await selector.locator('option[data-step-current=true]').getAttribute('value'),proof.current_moment)
      else assert.equal(await step(proof.current_moment).getAttribute('aria-current'),'step')
      await page.screenshot({path:path.join(output,`raw-native-${nativeCase}-history-${width}.png`),animations:'disabled'})
      await widget(root+'-'+history.id+'-return').locator('[data-command-id="return"]').click()
      await selectedEvidence(record)
    }else assert.equal(await widget(root+'-steps').count(),0)
    if(await peer('dialogue').isVisible())await peer('dialogue').click()
    const chat=widget(proof.companion).locator('textarea')
    await chat.fill('Local unsent draft — isolated observation',{timeout:15000})
    let geometry=null
    if(!compact){
      const dialogue=child.locator('ada-workspace-layout [data-region-id="dialogue"]').first()
      const separator=child.locator('ada-workspace-layout .workspace-separator:enabled').first()
      await separator.waitFor({timeout:15000})
      const initialWidth=Math.round((await dialogue.boundingBox()).width)
      await separator.press('Shift+ArrowRight')
      const newWidth=Math.round((await dialogue.boundingBox()).width)
      assert.ok(newWidth>=initialWidth+30,`Independent companion did not grow: ${initialWidth} -> ${newWidth}`)
      assert.equal(await (await iframe.elementHandle()).contentFrame(),child)
      assert.equal(await chat.inputValue(),'Local unsent draft — isolated observation')
      await selectedEvidence(record)
      await operations()
      await page.screenshot({path:path.join(output,`raw-native-${nativeCase}-resized.png`),animations:'disabled'})
      await separator.press('Home')
      assert.ok(Math.abs((await dialogue.boundingBox()).width-initialWidth)<3)
      const grip=panel.locator('.preview-resize')
      await grip.waitFor({timeout:15000})
      const initialHeight=Math.round((await iframe.boundingBox()).height)
      await grip.press('Shift+ArrowUp');await grip.press('Shift+ArrowUp')
      const newHeight=Math.round((await iframe.boundingBox()).height)
      assert.ok(newHeight<=initialHeight-80&&newHeight>=280,`Independent Preview did not shrink: ${initialHeight} -> ${newHeight}`)
      assert.equal(await (await iframe.elementHandle()).contentFrame(),child)
      assert.equal(await chat.inputValue(),'Local unsent draft — isolated observation')
      await selectedEvidence(record);await operations()
      await page.screenshot({path:path.join(output,`raw-native-${nativeCase}-viewport-resized.png`),animations:'disabled'})
      await grip.press('Home')
      assert.ok(Math.abs((await iframe.boundingBox()).height-initialHeight)<3)
      geometry={initialWidth,newWidth,initialHeight,newHeight,keyboard:true,reset:true,exactFrameAndInspectionPreserved:true}
    }else{
      assert.equal(await child.locator('.workspace-separator:visible').count(),0)
      if(await peer('result').isVisible())await peer('result').click()
      await selectedEvidence(record)
      await peer('dialogue').click()
    }
    if(proof.preview){
      await mode('pro').click()
      await widget(proof.preview).waitFor({state:'attached',timeout:15000})
      assert.equal(await widget(proof.preview).locator('iframe').count(),0)
      assert.equal(await widget(proof.preview).locator('.preview-resize:visible').count(),0)
      await mode('basic').click()
    }
    if(await peer('dialogue').isVisible())await peer('dialogue').click()
    assert.equal(await chat.inputValue(),'Local unsent draft — isolated observation')
    await page.screenshot({path:path.join(output,`raw-native-${nativeCase}-dialogue-${width}.png`),animations:'disabled'})
    const after=await api('/fixture/receipts')
    assert.deepEqual(after.preview_target,receipt.preview_target)
    assert.equal(after.receipts.length,receipt.receipts.length)
    assert.equal((await snapshot(child)).fingerprint,before.fingerprint)
    checks.push({check:'raw_source_native_activity_proposal_exact_browser',case:nativeCase,width,lang,geometry,
      proposalDigest:proof.proposal_digest,typedCopy:contextual,owner:exact,localInspectionPreserved:true,
      ...(authorityNative?{authorityPublication:proof.authority_publication}:{}),
      independentOperations:true,unsentDraft:true,humanAcceptance:false})
    await context.close();active=undefined
  }
}

async function advisoryCopyDelivery(){
  const proof=await api('/fixture/advisory-proof')
  assert.equal(proof.case,advisoryCase)
  assert.equal(proof.project_ref,'scenario:'+targetScenario)
  assert.equal(proof.synthetic_reviewed_reference,true)
  assert.equal(proof.native_model_called,false)
  assert.equal(!!proof.structural_group,untitledStructuralGroup)
  assert.equal(!!proof.required_notice,advisoryCase==='required_notice')
  for(const width of [1100,390]){
    const compact=width===390,lang=compact?'ru':'en',expected=proof.expected[lang]
    const {context,page}=await openPage(width,compact?844:960,{lang,theme:compact?'dark':'light'})
    const panel=page.locator('[data-webui-widget-id="host-preview"]'),iframe=panel.locator('iframe')
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const frame=await (await iframe.elementHandle()).contentFrame()
    const widget=id=>frame.locator(`[data-webui-widget-id=${JSON.stringify(id)}]`)
    const heading=widget(proof.heading),inline=heading.locator('.group-advice-inline'),details=heading.locator('.group-advice-disclosure')
    const essential=heading.locator('.group-description'),summary=details.locator('summary')
    const peer=frame.locator('[data-region-peer="result"]')
    if(await peer.isVisible())await peer.click()
    await heading.waitFor({timeout:30000})
    await heading.getByRole('heading',{name:expected.purpose,exact:true}).waitFor({timeout:15000})
    const checkEssential=async()=>{
      assert.equal(await essential.isVisible(),true)
      const actual=(await essential.innerText()).trim()
      assert.equal(actual,expected.guidance)
      if(proof.required_notice){
        const {expected_literal,fixture_data,source_to_moment}=proof.required_notice
        assert.equal(source_to_moment.moment_ref,'moment:'+proof.moment)
        assert.ok(actual.includes(expected_literal[lang])&&actual.includes(fixture_data[lang]))
        assert.ok(!expected.advice.includes(expected_literal[lang]))
      }
    }
    await checkEssential()
    if(untitledStructuralGroup){
      const expectedGroup=proof.structural_group,group=widget(expectedGroup.widget_id)
      await group.waitFor({timeout:15000})
      assert.equal(await group.getByRole('heading',{name:expectedGroup.previous_title[lang],exact:true}).count(),0)
      const container=group.locator('section.group').first()
      assert.equal(await container.locator(':scope > .group-header').count(),0)
      assert.equal(await container.getAttribute('data-layout'),expectedGroup.layout)
      for(const id of expectedGroup.member_ids)
        await group.locator(`[data-webui-widget-id=${JSON.stringify(id)}]`).waitFor({timeout:15000})
      checks.push({check:'structural_group_keeps_exact_existing_children_without_invented_heading',
        width,lang,source:expectedGroup.semantic_ref,existingChildren:expectedGroup.member_ids,layout:expectedGroup.layout})
    }
    const state=await snapshot(frame),initial=await api('/fixture/receipts'),exact=initial.receipts.at(-1).observed.destination
    assert.equal(state.scenario,targetScenario)
    assert.equal(state.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
    assert.equal(exact.expected_revision,proof.revision)
    const open=()=>details.evaluate(el=>el.open)
    const widthOf=async()=>Math.round((await heading.locator('section.group').boundingBox()).width)
    const initialWidth=await widthOf()
    let narrowedWidth=initialWidth
    const assertDisclosure=async(opened)=>{
      await summary.waitFor({timeout:15000});assert.equal(await inline.isVisible(),false)
      assert.equal((await summary.innerText()).trim(),lang==='ru'?'Подсказка':'Helpful tip')
      assert.equal(await open(),opened)
      assert.equal(await details.locator('p').isVisible(),opened)
      if(opened)assert.equal((await details.locator('p').innerText()).trim(),expected.advice)
      await checkEssential()
    }
    if(!compact){
      await inline.waitFor({timeout:15000});assert.equal(await details.isVisible(),false)
      assert.ok((await inline.innerText()).endsWith(expected.advice));assert.ok(initialWidth>520)
      await page.screenshot({path:path.join(output,`${advisoryCase}-advice-inline.png`),animations:'disabled'})
      const separator=frame.locator('ada-workspace-layout .workspace-separator:enabled').first()
      const companion=widget(proof.companion).locator('textarea')
      await companion.fill('Unsent separate advice witness')
      await separator.press('End')
      await assertDisclosure(false);narrowedWidth=await widthOf()
      assert.ok(narrowedWidth<=520&&narrowedWidth<initialWidth)
      await summary.press('Enter');await assertDisclosure(true)
      await page.screenshot({path:path.join(output,`${advisoryCase}-advice-narrowed-by-companion.png`),animations:'disabled'})
      await separator.press('Home');await inline.waitFor({timeout:15000})
      assert.equal(await details.isVisible(),false)
      await separator.press('End');await assertDisclosure(true)
      assert.equal(await companion.inputValue(),'Unsent separate advice witness')
      await separator.press('Home');await inline.waitFor({timeout:15000})
    }else{
      assert.ok(initialWidth<=520)
      await assertDisclosure(false)
      await page.screenshot({path:path.join(output,`${advisoryCase}-advice-compact-closed.png`),animations:'disabled'})
      await iframe.scrollIntoViewIfNeeded({timeout:15000})
      await summary.press('Space');await assertDisclosure(true)
      await page.screenshot({path:path.join(output,`${advisoryCase}-advice-compact-open.png`),animations:'disabled'})
      await summary.press('Enter');await assertDisclosure(false)
    }
    assert.equal(await (await iframe.elementHandle()).contentFrame(),frame)
    assert.equal((await snapshot(frame)).fingerprint,state.fingerprint)
    const after=await api('/fixture/receipts')
    assert.deepEqual(after.preview_target,initial.preview_target)
    checks.push({check:'advisory_copy_actual_capacity_essential_preserved',case:advisoryCase,width,lang,
      initialWidth,narrowedWidth,sameFrame:true,semanticDigest:proof.semantic_digest,authoredUiDigest:proof.authored_ui_digest,
      exactTarget:exact,essentialGuidanceVisible:true,keyboardDisclosure:true,localOpenStatePreserved:!compact,
      noOwnerEffects:true,nativeModelCalled:false,fixtureOnly:true,humanAcceptance:false,
      ...(proof.required_notice?{requiredNotice:proof.required_notice.source_to_moment,exactEssentialText:expected.guidance}:{})})
    await context.close();active=undefined
  }
}

async function activityLayoutDelivery(){
  const endpoint='/api/builder/ui-studio/activity-layout'
  const initial=await api('/fixture/receipts'),source=initial.authority_publication
  const sizePreferences=async()=>Object.fromEntries(Object.entries((await api('/api/personalization/current-user/preferences')).preferences)
    .filter(([key])=>key.startsWith('ui.surface_size.v1:')||key.startsWith('ui.modal_size.v1:')))
  const firstPreferences=await sizePreferences()
  const offer=(await api(`${endpoint}?object_type=scenario&object_id=${targetScenario}`)).offer
  assert.deepEqual(offer.address,{project_ref:source.project_ref,publication_ref:source.publication_ref,
    revision:source.revision,semantic_digest:source.semantic_digest,webui_digest:source.webui_digest})
  assert.equal(offer.adoption,'separate_experiment_only')
  assert.equal(offer.meaning.kind,'journey');assert.equal(offer.meaning.focus_region_ref,'region:result')
  assert.deepEqual(offer.realization.option_ids,['result','dialogue'])
  const response=await api(endpoint+'/experiments','POST',offer.address)
  assert.equal(response.model_calls,0)
  const experiment=response.experiment
  assert.equal(experiment.activity_layout_source_ref,source.publication_ref)
  assert.deepEqual(experiment.options.filter(row=>row.evaluation.passed).map(row=>row.option_id),['result','dialogue'])
  const id=experiment.experiment_id
  const read=async({label,width,lang,staged})=>{
    const compact=width===390
    const {context,page}=await openPage(width,compact?844:960,{lang,theme:compact?'dark':'light'})
    const panel=page.locator('[data-webui-widget-id="host-preview"]'),iframe=panel.locator('iframe')
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const child=await (await iframe.elementHandle()).contentFrame()
    const widget=id=>child.locator(`[data-webui-widget-id=${JSON.stringify(id)}]`)
    const heading=widget(offer.realization.primary_widget_id)
    const result=child.locator('[data-region-peer="result"]')
    if(await result.isVisible())await result.click()
    await heading.waitFor({timeout:30000})
    const before=await snapshot(child)
    const receipts=await api('/fixture/receipts'),exact=receipts.receipts.at(-1).observed.destination
    assert.equal(before.scenario,targetScenario)
    assert.equal(before.revision,staged?.revision??source.revision)
    assert.equal(before.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
    assert.equal(receipts.authority_head,source.revision)
    if(staged){
      assert.equal(receipts.studio_revision.base_publication_ref,source.publication_ref)
      assert.equal(exact.expected_ui_digest,staged.materialized_ui_digest)
      assert.equal(staged.authored_unchanged,true)
    }
    const names=await heading.getByRole('heading').allTextContents()
    assert.equal(names.length,1)
    const guidance=await heading.locator('.group-description').innerText()
    const dialogue=child.locator('ada-workspace-layout [data-region-id="dialogue"]').first()
    const plan=before.workspaces.find(row=>row.areas.some(area=>area.id==='dialogue')).areas.find(area=>area.id==='dialogue')
    const preferred=plan.size.preferredPx
    if(staged)assert.ok(staged.dialogue_widths.includes(preferred))
    let measured=null
    const chat=widget(offer.realization.companion_widget_id).locator('textarea')
    if(compact){
      const peer=child.locator('[data-region-peer="dialogue"]')
      await iframe.scrollIntoViewIfNeeded({timeout:15000})
      await peer.click();await chat.fill('Несохранённое уточнение')
      await result.click();assert.equal((await heading.locator('.group-description').innerText()).trim(),guidance.trim())
      await peer.click();assert.equal(await chat.inputValue(),'Несохранённое уточнение')
      await result.click()
    }else{
      measured=Math.round((await dialogue.boundingBox()).width)
      assert.ok(Math.abs(measured-preferred)<=2)
      assert.equal(await chat.isVisible(),true)
    }
    assert.equal(await (await iframe.elementHandle()).contentFrame(),child)
    assert.equal((await snapshot(child)).fingerprint,before.fingerprint)
    await page.screenshot({path:path.join(output,`activity-layout-${label}-${width}.png`),animations:'disabled'})
    await context.close();active=undefined
    return {heading:names[0].trim(),guidance:guidance.trim(),preferred,measured,lang,width,exact,compactDraft:compact}
  }
  const original=await read({label:'original',width:1440,lang:'en'})
  const originalCompact=await read({label:'original',width:390,lang:'ru'})
  for(const [option,width] of [['result',1440],['dialogue',1440],['dialogue',390]]){
    const staged=await api(`/fixture/studio/${option}?experiment_id=${encodeURIComponent(id)}`,'POST')
    const lang=width===390?'ru':'en'
    const observed=await read({label:option,width,lang,staged})
    const expected=width===390?originalCompact:original
    assert.equal(observed.heading,expected.heading);assert.equal(observed.guidance,expected.guidance)
    assert.ok(option==='result'?observed.preferred<expected.preferred:observed.preferred>expected.preferred)
    checks.push({check:'source_bound_activity_layout_alternative',option,observed,staged,
      source:offer.address,semanticRoles:offer.meaning,essentialCopyUnchanged:true,ownerUnchanged:true,modelCalls:0})
  }
  await api(`/fixture/revision/${source.revision}?advertise=true`,'POST')
  const restored=await api('/fixture/receipts')
  assert.deepEqual(restored.authority_publication,source)
  assert.deepEqual(await sizePreferences(),firstPreferences)
}

async function installedActivityLayoutDelivery(){
  const project=`object_type=scenario&object_id=${targetScenario}`
  const lifecycle=await api('/fixture/builder-delivery')
  const release=lifecycle.current_lock.slots['cw-builder']
  assert.equal(release.project_id,'adaos_builder')
  const origin=(await api('/fixture/receipts')).authority_publication
  const {offer}=await api(`/api/builder/ui-studio/activity-layout?${project}`)
  assert.equal(offer.address.publication_ref,origin.publication_ref)
  const {context,page}=await openPage(1440,960,{lang:'ru',theme:'dark'})
  const mode=page.locator('[data-webui-widget-id="activity-builder-mode"] [data-command-id="detailed"]')
  await mode.waitFor({timeout:75000})
  assert.equal(await page.locator('[data-webui-widget-id="ui-studio-actions"] [data-command-id="activity-layout"]').isVisible(),false)
  await mode.click()
  await page.locator('[data-webui-widget-id="design-workbench-views"] [data-command-id="ui-studio"]').click({timeout:20000})
  const action=page.locator('[data-webui-widget-id="ui-studio-actions"] [data-command-id="activity-layout"]')
  await action.waitFor({timeout:30000})
  assert.equal((await action.innerText()).trim(),'Сравнить ширину чата и результата')
  const invocationName='builder_sdk_control_skill.create_ui_studio_activity_layout'
  const previous=(await api(`/api/builder/ui-studio/state?${project}`)).experiment?.experiment_id??null
  await action.click()
  await page.waitForFunction(prior=>{
    const text=document.querySelector('[data-webui-widget-id="ui-studio-state"]')?.textContent??''
    const identity=text.match(/UIX-[A-F0-9]{12}/)?.[0]
    return !!identity&&identity!==prior
  },previous,{timeout:35000})
  const table=page.locator('[data-webui-widget-id="ui-studio-options"]')
  await table.getByText('Result focus',{exact:true}).waitFor({timeout:35000})
  await table.getByText('Dialogue focus',{exact:true}).waitFor({timeout:20000})
  const {experiment}=await api(`/api/builder/ui-studio/state?${project}`)
  assert.equal(experiment.activity_layout_source_ref,origin.publication_ref)
  assert.notEqual(experiment.experiment_id,previous)
  assert.deepEqual(experiment.options.filter(row=>row.evaluation.passed).map(row=>row.option_id),['result','dialogue'])
  await page.screenshot({path:path.join(output,'installed-builder-activity-proportions-ru.png'),animations:'disabled'})
  const preview=table.locator('[data-command-id="preview-option"]')
  await preview.waitFor({timeout:20000})
  const [popup]=await Promise.all([context.waitForEvent('page',{timeout:25000}),preview.click({timeout:20000})])
  const expected=`EXP-${experiment.experiment_id.slice(4)}-${experiment.selected_option_id.toUpperCase()}`
  await popup.locator(`[data-webui-widget-id=${JSON.stringify(offer.realization.primary_widget_id)}]`).waitFor({timeout:90000})
  const child=await snapshot(popup)
  const after=(await api(`/api/builder/ui-studio/state?${project}`)).experiment
  assert.equal(child.revision,expected);assert.equal(child.scenario,targetScenario)
  assert.equal(after.staged_revision,expected)
  const owner=await api('/fixture/receipts'),rebuild=owner.current_rebuild_receipt
  // The actual open link belongs to the exact navigation operation, not
  // the stand's separately advertised inline-Preview observation.
  const live=await api(`/api/builder/workbench/review-preview?source_webspace_id=desktop&operation_id=${encodeURIComponent(rebuild.operation_id)}`)
  assert.equal(live.destination.expected_revision,expected)
  assert.equal(child.fingerprint,'prototype_sha256_'+live.destination.expected_ui_digest.slice(7))
  assert.equal(child.fingerprint,rebuild.identity.source_fingerprint)
  assert.equal(owner.authority_head,origin.revision)
  await popup.screenshot({path:path.join(output,'installed-builder-activity-proportions-preview.png'),animations:'disabled'})
  checks.push({check:'installed_builder_pro_activity_comparison_exact_preview',release:release.release_digest,
    registryVersion:release.release,invocation:invocationName,experiment:experiment.experiment_id,preview:child,
    source:offer.address,destination:live.destination,unpublished:true,modelCalls:0,ownerUnchanged:true})
  await context.close();active=undefined
}

async function installedColdPreviewDelivery(){
  const read=()=>api('/fixture/cold-preview')
  const baseline=await read()
  assert.notEqual(baseline.observation.status,'ready')
  assert.equal(baseline.fixture_materializations,0)
  await api('/fixture/builder-delivery/upgrade','POST')
  const installedReceipt=await api('/fixture/builder-delivery')
  const {context,page}=await openPage(1440,960,{lang:'ru',theme:'dark'})
  const panel=page.locator('[data-webui-widget-id="design-preview-inline"]')
  const iframe=panel.locator('iframe')
  await panel.locator('[data-preview-status="not_selected"]').waitFor({timeout:75000})
  assert.equal(await iframe.isVisible(),false)
  const openButton=page.locator('[data-webui-widget-id="design-preview-commands"] [data-command-id="open"]')
  await openButton.waitFor({timeout:15000})
  const openSeparate=async()=>{
    const [separate]=await Promise.all([context.waitForEvent('page',{timeout:35000}),openButton.click({timeout:15000})])
    await separate.locator('[data-webui-widget-id="recipe-menu-cards"]').waitFor({timeout:75000})
    return separate
  }
  const started=Date.now()
  const first=await openSeparate()
  await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
  const firstReadyMs=Date.now()-started
  const exact=await read()
  const destination=exact.observation.destination
  assert.equal(exact.observation.status,'ready');assert.equal(exact.fixture_materializations,0)
  assert.equal(destination.expected_scenario_id,targetScenario)
  assert.equal(destination.expected_revision,'002');assert.equal(destination.preview_stage,'prototype')
  assert.equal((await snapshot(first)).fingerprint,'prototype_sha256_'+destination.expected_ui_digest.slice(7))
  for(const key of ['prototype','automation','delivery'])assert.deepEqual(exact.owner[key],baseline.owner[key])
  await first.close()
  const child=await (await iframe.elementHandle()).contentFrame()
  await child.locator('[data-webui-widget-id="recipe-add"] [data-command-id="add"]').click({timeout:20000})
  await child.getByText('Салат с огурцом',{exact:true}).waitFor({timeout:10000})
  const reopened=await openSeparate()
  const final=await read()
  assert.deepEqual(final.observation.destination,destination)
  assert.equal(final.observation.operation_id,exact.observation.operation_id)
  assert.deepEqual(final.owner,exact.owner)
  assert.equal((await snapshot(reopened)).fingerprint,(await snapshot(child)).fingerprint)
  assert.equal(await (await iframe.elementHandle()).contentFrame(),child)
  await child.getByText('Салат с огурцом',{exact:true}).waitFor({timeout:10000})
  await page.screenshot({path:path.join(output,'installed-builder-cold-preview-ready.png'),animations:'disabled'})
  checks.push({check:'installed_builder_cold_open_and_exact_reopen',
    release:installedReceipt.current_lock.slots['cw-builder'],firstReadyMs,destination,
    initialStatus:baseline.observation.status,initialTarget:baseline.target??null,
    independentLifecyclePreserved:true,selectedOnlyByUserAction:true,reopenedWithoutNewMaterialization:true,
    exactInlineInteractionPreserved:true,fixtureMaterializations:final.fixture_materializations,humanAcceptance:false})
  await context.close();active=undefined
}

async function nativeOrdinaryDelivery(){
  const proof=await api('/fixture/native-activity-proof')
  assert.equal(proof.automatic_selection.kind,'ordinary')
  assert.equal(proof.automatic_selection.selected_profile,null)
  assert.equal(proof.authoring_profile,'ordinary')
  const readRecords=()=>api('/fixture/native-directory-records')
  const initial=await readRecords()
  assert.deepEqual(Object.keys(initial).sort(),Object.keys(proof.collections).sort())
  for(const [identity,entry] of Object.entries(initial)){
    assert.equal(entry.generation,0)
    assert.equal(entry.bundle_digest,proof.runtime_directories[identity].bundle_digest)
    for(const row of entry.records){
      const {id,revision,...fields}=row
      assert.equal(revision,1);assert.deepEqual(fields,proof.records[id])
    }
  }
  for(const width of [1440,390]){
    const compact=width===390,lang=compact?'ru':'en'
    const {context,page}=await openPage(width,compact?844:960,{lang,theme:compact?'dark':'light'})
    const writes=[]
    page.on('request',r=>{if(new URL(r.url()).pathname==='/api/resources/operate')writes.push(r.postDataJSON())})
    const panel=page.locator('[data-webui-widget-id="host-preview"]'),iframe=panel.locator('iframe')
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const child=await (await iframe.elementHandle()).contentFrame()
    const widget=id=>child.locator(`[data-webui-widget-id=${JSON.stringify(id)}]`)
    const tabs=widget('prototype-sections')
    await tabs.waitFor({timeout:30000})
    const before=await snapshot(child),receipt=await api('/fixture/receipts'),exact=receipt.receipts.at(-1).observed.destination
    assert.equal(before.scenario,targetScenario)
    assert.equal(before.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
    assert.equal(exact.expected_ui_digest,proof.authority_publication.materialized_ui_digest)
    assert.deepEqual(receipt.authority_publication,proof.authority_publication)
    assert.equal(await child.locator('[data-webui-widget-id^="activity-"]').count(),0)
    const entries=Object.entries(proof.collections)
    for(const [identity,expected] of [...entries,...entries.slice(0,1)]){
      const tab=tabs.getByRole('tab',{name:expected.section.title[lang],exact:true})
      await tab.click({timeout:20000})
      const collection=widget(expected.view_id)
      await collection.waitFor({timeout:15000})
      assert.equal(await tab.getAttribute('aria-selected'),'true')
      for(const [other,entry] of entries)if(other!==identity)assert.equal(await widget(entry.view_id).isVisible(),false)
      const runtime=proof.runtime_directories[identity]
      for(const id of expected.records){
        const row=collection.locator(`[data-record-id=${JSON.stringify(id)}]`)
        await row.waitFor({timeout:20000})
        for(const [field,value] of Object.entries(proof.records[id])){
          const caption=runtime.choice_captions[field]?.[String(value)]?.[lang]??String(value)
          await row.getByText(caption,{exact:true}).waitFor({timeout:15000})
        }
      }
      assert.deepEqual(await readRecords(),initial)
      assert.equal(writes.length,0)
      assert.equal(await (await iframe.elementHandle()).contentFrame(),child)
      assert.equal((await snapshot(child)).fingerprint,before.fingerprint)
      await page.screenshot({path:path.join(output,`native-directory-${identity}-${width}.png`),animations:'disabled'})
    }
    const after=await api('/fixture/receipts')
    assert.deepEqual(after.preview_target,receipt.preview_target)
    assert.deepEqual(after.authority_publication,proof.authority_publication)
    checks.push({check:'native_automatic_ordinary_exact_independent_catalogs',case:nativeCase,width,lang,
      selection:proof.automatic_selection,authorityPublication:proof.authority_publication,
      independentCollectionNavigation:true,localizedReadOnlyValues:true,noActivityOverride:true,
      exactFramePreserved:true,noResourceWrites:true,recordsPreserved:initial,humanAcceptance:false,externalEffects:false})
    await context.close();active=undefined
  }
}

async function nativeResourceActivityDelivery(){
  const proof=await api('/fixture/native-activity-proof')
  const contextual=nativeCase==='loan_returns_context'
  assert.equal(proof.authoring_profile,contextual?'activity-resource-focus-v2':'activity-resource-focus-v1')
  assert.equal(proof.human_acceptance,false)
  const runtimeResource=proof.runtime_resource
  assert.ok(runtimeResource.resource_type.startsWith(`prototype.scenario.${targetScenario}.publication.`))
  assert.equal(runtimeResource.publication_ref,proof.authority_publication.publication_ref)
  const resourceState=()=>api('/fixture/native-resource-records')
  const initial=await resourceState()
  const ordered=rows=>[...rows].sort((a,b)=>a.id.localeCompare(b.id))
  assert.equal(initial.generation,0)
  assert.deepEqual(ordered(initial.records.map(({revision,...row})=>row)),ordered(Object.values(proof.records)))
  assert.ok(initial.records.every(row=>row.revision===1))
  const root='activity-'+proof.activity_id, draftText='Unsent return note — isolated local draft'
  // A single committed Prototype owner and resource bundle survive both
  // contexts. Each context performs a different source-admitted local
  // transition; there is no fixture mutation/reset endpoint.
  for(const width of [1440,390]){
    const compact=width===390,lang=compact?'ru':'en'
    const {context,page}=await openPage(width,compact?844:960,{lang,theme:compact?'dark':'light'})
    const requests=[]
    page.on('request',r=>{if(new URL(r.url()).pathname==='/api/resources/operate')requests.push(r.postDataJSON())})
    const panel=page.locator('[data-webui-widget-id="host-preview"]'),iframe=panel.locator('iframe')
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const child=await (await iframe.elementHandle()).contentFrame()
    const widget=id=>child.locator(`[data-webui-widget-id=${JSON.stringify(id)}]`)
    const peer=id=>child.locator(`[data-region-peer=${JSON.stringify(id)}]`)
    await widget(root+'-goal').waitFor({timeout:30000})
    const before=await snapshot(child),receipt=await api('/fixture/receipts'),exact=receipt.receipts.at(-1).observed.destination
    assert.equal(before.scenario,targetScenario)
    assert.equal(before.fingerprint,'prototype_sha256_'+exact.expected_ui_digest.slice(7))
    assert.equal(exact.expected_ui_digest,proof.authority_publication.materialized_ui_digest)
    assert.deepEqual(receipt.authority_publication,proof.authority_publication)
    assert.equal(await widget(root+'-steps').count(),0)
    if(await peer('result').isVisible())await peer('result').click()
    const collection=widget(proof.collection),details=widget(proof.details)
    const rowFor=subject=>collection.locator(`[data-record-id=${JSON.stringify(proof.records[subject].id)}]`)
    const statusText=value=>runtimeResource.status_labels[value][lang]
    const checkDetails=async(subject,status)=>{
      const row=proof.records[subject]
      await details.getByText(row[proof.fields.title],{exact:true}).waitFor({timeout:20000})
      await details.getByText(row[proof.fields.borrower],{exact:true}).waitFor({timeout:15000})
      await details.getByText(statusText(status),{exact:true}).waitFor({timeout:15000})
      await rowFor(subject).getByText(statusText(status),{exact:true}).waitFor({timeout:15000})
      if(contextual){
        const copy=proof.record_copy_witness,param=copy.parameters[0]
        assert.equal(param.field_ref,proof.fields.title)
        const expected=copy.translations[lang].replaceAll(`{${param.name}}`,row[param.field_ref])
        const title=details.locator('ion-card-title').filter({hasText:expected})
        await title.waitFor({timeout:15000})
        assert.equal((await title.innerText()).trim(),expected)
      }
    }
    const select=async(subject,status)=>{
      await rowFor(subject).click({timeout:20000})
      await checkDetails(subject,status)
      assert.equal(await rowFor(subject).getAttribute('aria-selected'),'true')
    }
    // This actual raw model chose an explicit inline editor. No hidden owner
    // command, alternate form or mock response may satisfy the witness.
    assert.equal(proof.editor_surface,'inline')
    const btn=widget(proof.editor).locator(`[data-command-id=${JSON.stringify(proof.command)}]`)
    const waitDisabled=async(disabled)=>{
      await btn.waitFor({timeout:15000})
      await child.waitForFunction(({view,command,disabled})=>{
        const host=document.querySelector(`[data-webui-widget-id=${JSON.stringify(view)}] [data-command-id=${JSON.stringify(command)}]`)
        if(!host)return false
        const native=host.shadowRoot?.querySelector('button')
        return Boolean(host.disabled||native?.disabled||host.getAttribute('aria-disabled')==='true')===disabled
      },{view:proof.editor,command:proof.command,disabled},{timeout:15000})
    }
    const baseline=await resourceState()
    assert.equal(baseline.generation,compact?1:0)
    // The actual candidate may choose explicit open-detail activation rather
    // than inline automatic display. Exercise that source-authored affordance
    // instead of assuming the earlier witness's selection presentation.
    if(!compact){
      if(await details.isVisible())await checkDetails('L1','out')
      else await select('L1','out')
    }
    await select('L3','returned');await waitDisabled(true)
    assert.deepEqual(await resourceState(),baseline)
    const subject=compact?'L1':'L2'
    await select(subject,'out');await waitDisabled(false)
    if(contextual){
      // Ionic reflects aria-label into its native shadow button, so assert
      // the actual accessible name rather than the host's attribute.
      await widget(proof.editor).getByRole('button',{name:proof.command_label[lang],exact:true}).waitFor({timeout:15000})
      assert.equal((await btn.textContent()).trim(),proof.command_label[lang])
    }
    assert.deepEqual(await resourceState(),baseline)
    assert.equal(requests.length,0)
    if(await peer('dialogue').isVisible())await peer('dialogue').click()
    const chat=widget(proof.companion).locator('textarea')
    await chat.fill(draftText,{timeout:15000})
    let geometry=null
    if(!compact){
      const dialogue=child.locator('ada-workspace-layout [data-region-id="dialogue"]').first()
      const separator=child.locator('ada-workspace-layout .workspace-separator:enabled').first()
      const grip=panel.locator('.preview-resize')
      await separator.waitFor({timeout:15000});await grip.waitFor({timeout:15000})
      const initialWidth=Math.round((await dialogue.boundingBox()).width),initialHeight=Math.round((await iframe.boundingBox()).height)
      await separator.press('Shift+ArrowRight')
      const newWidth=Math.round((await dialogue.boundingBox()).width)
      await grip.press('Shift+ArrowUp');await grip.press('Shift+ArrowUp')
      const newHeight=Math.round((await iframe.boundingBox()).height)
      assert.ok(newWidth>=initialWidth+30&&newHeight<=initialHeight-80)
      assert.equal(await (await iframe.elementHandle()).contentFrame(),child)
      await checkDetails(subject,'out');assert.equal(await chat.inputValue(),draftText)
      assert.deepEqual(await resourceState(),baseline)
      await page.screenshot({path:path.join(output,'native-loans-resized.png'),animations:'disabled'})
      await separator.press('Home');await grip.press('Home')
      assert.ok(Math.abs((await dialogue.boundingBox()).width-initialWidth)<3&&Math.abs((await iframe.boundingBox()).height-initialHeight)<3)
      geometry={initialWidth,newWidth,initialHeight,newHeight,exactFramePreserved:true,localAndResourceStatePreserved:true}
    }else{
      await peer('result').click();await checkDetails(subject,'out')
      await peer('dialogue').click();assert.equal(await chat.inputValue(),draftText)
      await peer('result').click()
    }
    await page.screenshot({path:path.join(output,`native-loans-before-${width}.png`),animations:'disabled'})
    // The authored real command includes an ordinary confirmation. Cancel
    // the first decision, then accept exactly one local transition.
    const alert=child.locator('ion-alert').last()
    if(compact){
      // A longer generated result may require scrolling both the host and
      // its exact child. Bring the actual iframe into view first; then the
      // ordinary child scroll can reach the command without force-clicking.
      await iframe.scrollIntoViewIfNeeded({timeout:15000})
      await btn.scrollIntoViewIfNeeded({timeout:15000})
    }
    await btn.click({timeout:15000});await alert.waitFor({timeout:15000})
    if(contextual)await alert.getByRole('button',{name:proof.command_label[lang],exact:true}).waitFor({timeout:15000})
    assert.deepEqual(await resourceState(),baseline)
    assert.equal(requests.length,0)
    await alert.locator('button').first().click()
    await alert.waitFor({state:'hidden',timeout:15000})
    assert.deepEqual(await resourceState(),baseline)
    await btn.click({timeout:15000});await alert.waitFor({timeout:15000})
    const response=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/resources/operate',{timeout:20000})
    void response.catch(()=>{})
    await alert.locator('button').last().click()
    const result=await response,body=await result.json()
    assert.ok(result.ok()&&body.ok!==false,JSON.stringify(body))
    assert.equal(requests.length,1)
    const request=requests[0]
    assert.equal(request.resource_type,runtimeResource.resource_type)
    assert.equal(request.record_id,proof.records[subject].id)
    assert.equal(request.operation_id,'update')
    assert.equal(request.context.prototype_command_id,proof.command)
    assert.deepEqual(request.payload,{[proof.fields.status]:'returned'})
    const expected=structuredClone(baseline.records)
    const chosen=expected.find(row=>row.id===proof.records[subject].id)
    chosen[proof.fields.status]='returned';chosen.revision+=1
    const after=await resourceState()
    assert.equal(after.generation,baseline.generation+1)
    assert.deepEqual(ordered(after.records),ordered(expected))
    await checkDetails(subject,'returned');await waitDisabled(true)
    assert.equal(await rowFor(subject).getAttribute('aria-selected'),'true')
    assert.deepEqual(await resourceState(),after)
    await page.screenshot({path:path.join(output,`native-loans-after-${width}.png`),animations:'disabled'})
    if(await peer('dialogue').isVisible())await peer('dialogue').click()
    assert.equal(await chat.inputValue(),draftText)
    assert.equal(await (await iframe.elementHandle()).contentFrame(),child)
    assert.equal((await snapshot(child)).fingerprint,before.fingerprint)
    const final=await api('/fixture/receipts')
    assert.deepEqual(final.preview_target,receipt.preview_target)
    assert.deepEqual(final.authority_publication,receipt.authority_publication)
    assert.deepEqual(await resourceState(),after)
    checks.push({check:'raw_resource_activity_exact_owner_and_local_transition',case:nativeCase,width,lang,geometry,
      authorityPublication:proof.authority_publication,resourceType:runtimeResource.resource_type,
      selectedRecord:subject,request,recordsBefore:baseline.records,recordsAfter:after.records,
      conditionAndPreservation:true,cancelNoMutation:true,lockedRepeat:true,selectionNoMutation:true,
      localDraftPreserved:true,exactFramePreserved:true,humanAcceptance:false,externalEffects:false,
      ...(contextual?{typedSelectedRecordCopy:proof.record_copy_witness,localizedCommandLabel:proof.command_label[lang]}:{})})
    await context.close();active=undefined
  }
}
try{
  if(installedModelReview){
    const {installedNativeModelReview}=await import('./installed-native-model-review.mjs')
    await installedNativeModelReview({api,openPage,snapshot,output,checks})
  }else if(installedCopySuggestion){
    const {installedNativeCopySuggestion}=await import('./installed-native-copy-suggestion.mjs')
    await installedNativeCopySuggestion({api,openPage,snapshot,output,checks,checkRefinement:installedCopyRefinement})
  }else if(installedActivityAdvice){
    const {installedNativeActivityAdvice}=await import('./installed-native-activity-advice.mjs')
    await installedNativeActivityAdvice({api,openPage,snapshot,output,checks,checkCoach:installedActivityAdviceCoach})
  }else if(installedActivityOrder){
    const {installedNativeActivityOrder}=await import('./installed-native-activity-order.mjs')
    await installedNativeActivityOrder({api,openPage,snapshot,output,checks,checkSuggestion:installedActivityOrderSuggestion,
      checkRefinement:installedActivityOrderRefinement})
  }else if(installedEvolution){
    const {installedNativeEvolution}=await import('./installed-native-evolution.mjs')
    await installedNativeEvolution({api,openPage,snapshot,output,checks,checkReversal:installedReversal})
  }else if(nativeOptionReview){
    await reviewNativeEvolution()
  }else if(activityLayoutInstalled){
    await installedActivityLayoutDelivery()
  }else if(activityLayoutExperiment){
    await activityLayoutDelivery()
  }else if(advisoryCase){
    await advisoryCopyDelivery()
  }else if(automationRetry){
    await installedAutomationRetry()
  }else if(installedNative){
    await installedNativeDelivery()
  }else if(coldPreview){
    await installedColdPreviewDelivery()
  }else if(activityAdoption){
    await installedActivityDelivery()
  }else if(installed){
    await installedDelivery()
  }else if(pmInteractive){
    const rehearsal = await openPage(1440, 960, {lang: 'ru'})
    console.log('Product Manager rehearsal is open. Close the window to finish.')
    if (!rehearsal.page.isClosed()) await rehearsal.page.waitForEvent('close', {timeout: 0})
    active = undefined
  }else if(boundDecision){
    await boundDecisions()
  }else if(activityNative){
    if(activityNativeProposed&&nativeOrdinaryCase)await nativeOrdinaryDelivery()
    else if(activityNativeProposed&&nativeResourceCase)await nativeResourceActivityDelivery()
    else if(activityNativeProposed)await proposedNativeActivityDelivery()
    else await nativeActivityDelivery()
  }else if(nativeCase){
    await nativeDelivery()
  }else if(decisionWitness && decisionOnly){
    await api('/fixture/revision/002?advertise=true','POST')
    await decisions(await open(1440,960))
  }else{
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
  const beforeRevocation=await api('/fixture/receipts')
  const revocation=await api('/fixture/preview-revoke','POST')
  assert.equal(revocation.selected.revision,'003');assert.equal(revocation.materialized.expected_revision,'002')
  await compact.panel.locator('[data-preview-status="denied"], [data-preview-status="unavailable"], [data-preview-status="stale"]').waitFor({timeout:24000})
  await compact.iframe.waitFor({state:'hidden',timeout:5000})
  await compact.child.locator('[data-webui-widget-id="editions-inspection"]').waitFor({state:'detached',timeout:5000})
  const revoked=await snapshot(compact.child).catch(()=>({frameUnavailable:true}))
  assert.notEqual(revoked.previewStatus,'ready')
  // On denied owner read the child may discard its local room/render state.
  // The server's retained materialization receipt, not the now hidden
  // client snapshot, proves that no successor revision was materialized.
  const afterRevocation=await api('/fixture/receipts')
  assert.equal(afterRevocation.preview_target.revision,'003')
  assert.equal(afterRevocation.receipts.length,beforeRevocation.receipts.length)
  assert.ok(beforeRevocation.current_rebuild_receipt)
  assert.deepEqual(afterRevocation.current_rebuild_receipt,beforeRevocation.current_rebuild_receipt)
  await compact.page.screenshot({path:path.join(output,'390-owner-revoked.png'),animations:'disabled'})
  checks.push({check:'owner_revoked_without_new_materialization',revocation,child:revoked,
    retainedRebuild:afterRevocation.current_rebuild_receipt})
  await compact.context.close();active=undefined
  if(decisionWitness){
    await api('/fixture/revision/002?advertise=true','POST')
    const decisionPage=await open(1440,960)
    await decisions(decisionPage)
  }
  }
  await writeFile(path.join(output,'receipt.json'),JSON.stringify({ok:true,...(pmInteractive?{interactive:true}:{}),checks,errors,routing:{logical:runtime.origin,isolated:core.origin,observations:proxyReads.filter(row=>row.authority===runtime.host).slice(-60)}},null,2))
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
