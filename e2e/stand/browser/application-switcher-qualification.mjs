/**
 * Observe the production shell switcher against an explicitly admitted local
 * qualification Webspace. No source debug globals, placement mirroring, or
 * business action replay. The driver prepares the same exact releases once.
 */
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import { performance } from 'node:perf_hooks'
import { chromium } from './node_modules/playwright/index.mjs'
import { observeSwitchProviderWire } from './application-switch-provider-wire.mjs'
import { installSwitchInputObservation, switchPresentationQualification, warmUsefulDataQualification } from './browser-data-readiness.mjs'

const api = process.env.ADAOS_E2E_API || 'http://127.0.0.1:8777'
const client = process.env.ADAOS_E2E_CLIENT || 'http://127.0.0.1:8100'
const token = process.env.ADAOS_E2E_HUB_TOKEN
const room = process.env.ADAOS_E2E_WEBSPACE
const subnet = process.env.ADAOS_E2E_SUBNET_ID
const outputPath = path.resolve(process.env.ADAOS_E2E_ARTIFACT_DIR || 'e2e/artifacts/rcp-application-switcher')
const cases = JSON.parse(process.env.ADAOS_E2E_PROJECTION_CASES || '[]')
const pairs = Number(process.env.ADAOS_E2E_MEASURED_PAIRS || 20)
const warmupPairs = Number(process.env.ADAOS_E2E_WARMUP_PAIRS || 2)
const compact = process.env.ADAOS_E2E_COMPACT === '1'
const requireBoundRuntime = process.env.ADAOS_E2E_REQUIRE_BOUND_RUNTIME === '1'
const qualifyPresentation = process.env.ADAOS_E2E_QUALIFY_PRESENTATION === '1'
const traceExactProviderWire = process.env.ADAOS_E2E_TRACE_EXACT_PROVIDER_WIRE === '1'
const transportRepublishProbe = process.env.ADAOS_E2E_TRANSPORT_REPUBLISH_PROBE === '1'
const coldLauncherProbe = process.env.ADAOS_E2E_COLD_LAUNCHER_PROBE === '1'
const latencyLimit = process.env.ADAOS_E2E_MAX_WARM_USEFUL_DATA_P95_MS
const maxWarmUsefulDataP95Ms = latencyLimit ? Number(latencyLimit) : null
if (maxWarmUsefulDataP95Ms !== null) {
  assert.ok(Number.isFinite(maxWarmUsefulDataP95Ms) && maxWarmUsefulDataP95Ms > 0 &&
    requireBoundRuntime && qualifyPresentation && !coldLauncherProbe,
    'Warm latency qualification requires a positive limit and bound current-data observations')
}
const viewport = compact ? {width:390,height:844} : {width:1440,height:900}
const localHost = value => ['localhost','127.0.0.1','[::1]'].includes(new URL(value).hostname)
assert.ok(localHost(api) && localHost(client), 'this profile is local-only')
assert.ok(token && subnet && room?.startsWith('desktop-codex-'), 'explicit authorized test room required')
assert.equal(cases.length, coldLauncherProbe ? 1 : 2, 'exact release cases are required')
if (coldLauncherProbe) assert.ok(room.startsWith('desktop-codex-rcp-cold-'), 'explicit cold test room required')
for (const entry of cases) {
  assert.match(entry.application_id, /^[a-z0-9][a-z0-9_.-]{0,127}$/)
  assert.match(entry.release_digest, /^sha256:[0-9a-f]{64}$/)
  if (entry.runtime_authority_digest !== undefined)
    assert.match(entry.runtime_authority_digest, /^sha256:[0-9a-f]{64}$/)
  assert.ok(entry.scenario_id)
}
if (!coldLauncherProbe) assert.notEqual(cases[0].scenario_id, cases[1].scenario_id)
assert.ok(Number.isInteger(pairs) && pairs > 0 && pairs <= 100)
assert.ok(Number.isInteger(warmupPairs) && warmupPairs >= 1 && warmupPairs <= 10)
// The workstation moves artifacts onto its scratch volume using a junction.
// Compare real paths; the Python driver has already created the distinct run.
const artifacts = await fs.realpath('e2e/artifacts')
const output = await fs.realpath(outputPath)
const relativeOutput = path.relative(artifacts, output)
assert.ok(relativeOutput && relativeOutput !== '..' &&
  !relativeOutput.startsWith('..'+path.sep) && !path.isAbsolute(relativeOutput),
  'use a distinct E2E artifact directory')
try {
  await fs.access(path.join(output,'results.json'))
  throw new Error('preserve the previous qualification receipt')
} catch(error) {
  if(error.code !== 'ENOENT') throw error
}

const report = {
  schema:coldLauncherProbe?'adaos.rcp.live_cold_application_launcher.v1':'adaos.rcp.live_application_switcher.v1',
  startedAt:new Date().toISOString(),
  room, cases, viewport, pairs:coldLauncherProbe?0:pairs, warmupPairs:coldLauncherProbe?0:warmupPairs,
  expectedMeasuredSamples:coldLauncherProbe?1:pairs*2, samples:[], errors:[],
  clientCommit:process.env.ADAOS_E2E_CLIENT_SHA || null,
  buildDigest:process.env.ADAOS_E2E_CLIENT_BUILD_DIGEST || null,
  requireBoundRuntime, qualifyPresentation, coldLauncherProbe,
}
const checkpoint = () => fs.writeFile(path.join(output,'results.json'), JSON.stringify(report,null,2)+'\n')
const core = async suffix => {
  const response = await fetch(api+suffix,{headers:{'X-AdaOS-Token':token},signal:AbortSignal.timeout(20000)})
  assert.ok(response.ok, 'Core observation HTTP '+response.status)
  return response.json()
}
const materialization = () => core('/api/node/yjs/webspaces/'+encodeURIComponent(room)+'/materialization?include_runtime=0')
const startup = await core('/api/ping')
report.runtime = startup.runtime?.source
report.runtimeInstanceId = startup.runtime?.runtime_instance_id
if (process.env.ADAOS_E2E_CORE_SHA) assert.equal(report.runtime?.commit,process.env.ADAOS_E2E_CORE_SHA)
const initial = await materialization()
const initialScenario = initial.materialization?.current_scenario
assert.ok(coldLauncherProbe ? initialScenario==='web_desktop' :
  cases.some(entry => entry.scenario_id === initialScenario),
  coldLauncherProbe ? 'cold launcher must start at Home' : 'prepare the two cases before browser measurement')
assert.equal(initial.materialization?.ready,true)

const browser = await chromium.launch({
  headless:true,
  ...(process.env.CHROME_BIN ? {executablePath:process.env.CHROME_BIN} : {}),
})
const context = await browser.newContext({viewport,serviceWorkers:'block'})
await context.addInitScript(installSwitchInputObservation)
await context.addInitScript(({api,token,room,subnet})=>{
  window.__ADAOS_BASE__=api; window.__ADAOS_TOKEN__=token
  window.__ADAOS_FIXED_RUNTIME_BASE__=api
  for (const [key,value] of Object.entries({
    adaos_device_id:'e2e-rcp-'+room,adaos_webspace_id:room,
    adaos_hub_base:api,adaos_local_hub_base:api,adaos_try_local_hub:'1',adaos_hub_token:token,
    adaos_local_subnet_id:subnet,adaos_selected_zone:'lo',adaos_last_used_zone:'lo',adaos_lang:'en',
  })) localStorage.setItem(key,value)
},{api,token,room,subnet})
const page = await context.newPage()
// This qualification measures local browser/Core only. Do not route the
// test-room credential to another subnet or depend on external UI assets.
await page.route('**/*', route => {
  const url=route.request().url()
  return /^(data|blob|about):/.test(url) || localHost(url) ? route.continue() : route.abort()
})
await page.routeWebSocket(url=>!localHost(url.href),
  route=>route.close({code:1008,reason:'outside local qualification'}))
const providerOrigins = [new URL(api).origin, new URL(client).origin]
const physicalRuntimePort = startup.runtime?.runtime_port
if (Number.isInteger(physicalRuntimePort) && physicalRuntimePort > 0 && physicalRuntimePort <= 65535) {
  const physical = new URL(api)
  physical.port = String(physicalRuntimePort)
  providerOrigins.push(physical.origin)
}
const finishProviderWire = traceExactProviderWire
  ? observeSwitchProviderWire(page, {origins:providerOrigins, room, cases}) : null
page.on('pageerror', error => report.errors.push({kind:'pageerror',type:error.name||'Error'}))
// Keep the observation request distinct from the navigation/paint budget.
// Only record the contract state and HTTP outcome, never headers or cookies.
const switchReads = new Map()
const switchReadRows = new WeakMap()
const launcherReads = new Map()
const rebuildReads = new Map()
report.rebuildReads = []
report.launcherReads = []
// Distinguish the local qualification artifact carrier from an admitted
// Core observation or an Open failure. Retain only static path metadata, not
// query credentials, document text or business response bodies.
report.staticAssetFailures = []
report.staticAssetFailureTotal = 0
const recordStaticAssetFailure=(request,condition)=>{
  const url=new URL(request.url())
  if(url.origin!==new URL(client).origin || !['script','stylesheet','font','image'].includes(request.resourceType())) return
  report.staticAssetFailureTotal++
  if(report.staticAssetFailures.length<32)report.staticAssetFailures.push({path:url.pathname.slice(0,200),
    resourceType:request.resourceType(),condition})
}
const openIntents = new Map()
const httpOpenReads = new Map()
const recordOpenIntent = (payload, transport) => {
  if ((!requireBoundRuntime && !coldLauncherProbe) || !payload || typeof payload !== 'object' ||
      typeof payload.navigation_id !== 'string') return
  const rows = openIntents.get(payload.navigation_id) || []
  const row={transport, observedAtMs:performance.now(), request_source:payload.request_source,
    scenario_id:payload.scenario_id, expected_application_id:payload.expected_application_id,
    expected_release_digest:payload.expected_release_digest, expected_runtime_authority_digest:payload.expected_runtime_authority_digest}
  rows.push(row)
  openIntents.set(payload.navigation_id, rows)
  return {row,navigationId:payload.navigation_id}
}
const switchTimingKeys=['describe_state_before','resolve_manifest_policy','verify_application_release',
  'desktop_access_admission','desktop_access_recheck',
  'prepare_scenario_runtime','verify_attached_runtime_authority','describe_rebuild_before',
  'read_materialization_scenario_before','persist_current_scenario','sync_listing','wait_existing_rebuild',
  'validate_scenario','schedule_background_rebuild','wait_rebuild','total']
const recordOpenAck = (witness, ok, data) => {
  if (!witness || witness.row.ack) return
  const timing = data?.timings_ms
  // The receipt is passive. Do not log the response body, error detail,
  // credentials or identifiers from a different admitted request.
  witness.row.ack={observedAtMs:performance.now(),ok:ok===true,
    accepted:data?.accepted===true,exactRequest:data?.request_id===witness.navigationId,
    runtimeAuthorityDigest:typeof data?.runtime_authority_digest==='string' &&
      /^sha256:[0-9a-f]{64}$/.test(data.runtime_authority_digest)?data.runtime_authority_digest:null,
    exactRuntimeAuthority:typeof witness.row.expected_runtime_authority_digest==='string' &&
      data?.runtime_authority_digest===witness.row.expected_runtime_authority_digest,
    coreSwitchTimings:Object.fromEntries(switchTimingKeys.filter(key=>Number.isFinite(timing?.[key])&&timing[key]>=0)
      .map(key=>[key,timing[key]]))}
}
page.on('websocket', ws => {
  const pending=new Map()
  ws.on('framesent', frame => {
    try {
      if (typeof frame.payload !== 'string') return
      const envelope=JSON.parse(frame.payload)
      if (envelope.ch==='events' && envelope.t==='cmd' && envelope.kind==='desktop.scenario.set') {
        const witness=recordOpenIntent(envelope.payload,'ws')
        if(witness && typeof envelope.id==='string') pending.set(envelope.id,witness)
      }
    } catch { /* Non-control frames are not part of this witness. */ }
  })
  ws.on('framereceived', frame => {
    try {
      if (typeof frame.payload !== 'string') return
      const envelope=JSON.parse(frame.payload)
      if (envelope.ch==='events' && envelope.t==='ack' && pending.has(envelope.id)) {
        recordOpenAck(pending.get(envelope.id),envelope.ok,envelope.data)
        pending.delete(envelope.id)
      }
    } catch { /* Do not read or retain unrelated control payloads. */ }
  })
  ws.on('close',()=>pending.clear())
})
report.switchReads = []
const isSwitchRead = request => new URL(request.url()).pathname.endsWith('/application-switches')
const isRebuildRead = request => new URL(request.url()).pathname==='/api/node/yjs/webspaces/'+encodeURIComponent(room)+'/rebuild'
const launcherPrefix='/api/node/yjs/webspaces/'+encodeURIComponent(room)+'/application-launchers/'
page.on('request', request => {
  if ((requireBoundRuntime || coldLauncherProbe) && request.method()==='POST' &&
      new URL(request.url()).pathname==='/api/node/yjs/webspaces/'+encodeURIComponent(room)+'/scenario') {
    try {
      const witness=recordOpenIntent(request.postDataJSON(),'http')
      if(witness)httpOpenReads.set(request,witness)
    } catch {}
  }
  if (isSwitchRead(request)) {
    const row = {startedAt:new Date().toISOString(), started:performance.now()}
    switchReads.set(request,row)
    switchReadRows.set(request,row)
    report.switchReads.push(row)
  }
  if (coldLauncherProbe && request.method()==='GET') {
    const url=new URL(request.url())
    if (url.pathname.startsWith(launcherPrefix)) {
      const row={startedAt:new Date().toISOString(), started:performance.now(),
        scenario_id:decodeURIComponent(url.pathname.slice(launcherPrefix.length)),
        expected_application_id:url.searchParams.get('application_id'),
        expected_release_digest:url.searchParams.get('release_digest')}
      launcherReads.set(request,row)
      report.launcherReads.push(row)
    }
  }
  if (requireBoundRuntime && isRebuildRead(request)) {
    const row={startedAt:new Date().toISOString(),started:performance.now()}
    rebuildReads.set(request,row)
    report.rebuildReads.push(row)
  }
})
page.on('response', response => {
  if(response.status()>=400)recordStaticAssetFailure(response.request(),'http_'+response.status())
  const switchRead=switchReadRows.get(response.request())
  if(switchRead)switchRead.responseAtMs=performance.now()
  const row=launcherReads.get(response.request())
  if(row) row.responseAtMs=performance.now()
})
page.on('requestfailed', request => {
  recordStaticAssetFailure(request,String(request.failure()?.errorText||'request_failed').slice(0,100))
  httpOpenReads.delete(request)
  const launcher=launcherReads.get(request)
  if(launcher) {
    launcher.durationMs=performance.now()-launcher.started
    launcher.outcome='request_failed'
    launcherReads.delete(request)
  }
  const rebuild=rebuildReads.get(request)
  if (rebuild) {
    rebuild.durationMs=performance.now()-rebuild.started
    rebuild.outcome='request_failed'
    rebuildReads.delete(request)
  }
  const row=switchReads.get(request)
  if (!row) return
  row.durationMs=performance.now()-row.started
  row.outcome='request_failed'
  switchReads.delete(request)
})
page.on('requestfinished', async request => {
  const open=httpOpenReads.get(request)
  if(open) {
    httpOpenReads.delete(request)
    try {
      const response=await request.response()
      const body=await response?.json()
      recordOpenAck(open,!!response?.ok()&&body?.ok===true,body)
    } catch { /* Missing reply is an observation, not retry authority. */ }
  }
  const launcher=launcherReads.get(request)
  if(launcher) {
    launcher.durationMs=performance.now()-launcher.started
    launcherReads.delete(request)
    try {
      const response=await request.response()
      launcher.http=response?.status()
      const body=await response?.json()
      for(const key of ['schema','webspace_id','scenario_id','state','reason','open_precondition',
        'application_id','release_digest','runtime_authority_digest','placement_state']) launcher['observed_'+key]=body?.[key]
    } catch { launcher.outcome='response_unavailable' }
  }
  const rebuild=rebuildReads.get(request)
  if (rebuild) {
    rebuild.durationMs=performance.now()-rebuild.started
    rebuildReads.delete(request)
    try {
      const response=await request.response()
      rebuild.http=response?.status()
      const body=await response?.json()
      const observed=body?.rebuild
      rebuild.request_id=observed?.request_id
      rebuild.status=observed?.status
      rebuild.pending=observed?.pending
      rebuild.runtime_authority_digest=observed?.runtime_authority_digest
      rebuild.materialization_ready=observed?.materialization?.ready
    } catch { rebuild.outcome='response_unavailable' }
  }
  const row=switchReads.get(request)
  if (!row) return
  row.durationMs=performance.now()-row.started
  switchReads.delete(request)
  try {
    const response=await request.response()
    row.status=response?.status()
    const body=await response?.json()
    row.state=body?.state
    row.reason=body?.reason
    row.condition=body?.condition
    row.entryCount=Array.isArray(body?.entries) ? body.entries.length : null
  } catch { row.outcome='response_unavailable' }
})
const cssId = value => JSON.stringify(value)
const badge = page.locator('ada-application-switcher .scenario-badge')
const menu = page.locator('.application-switch-menu:visible')
const visibleWidgetIds = () => page.locator('ada-desktop [data-webui-widget-id]:visible')
  .evaluateAll(elements=>[...new Set(elements.map(el=>el.getAttribute('data-webui-widget-id')).filter(Boolean))].slice(0,64))
const ids = new Map()
let lastSwitchInputSequence = 0

// Observe the production widget-host readiness contract. No business text,
// credentials or data contents are collected. A visible layout shell alone
// does not prove that its dynamic renderer or runtime data is usable.
function presentationSnapshot({scenario,wantedIds,requireReady=false}) {
  const button=document.querySelector('ada-application-switcher .scenario-badge')
  const current=button?.getAttribute('data-scenario-id')===scenario &&
    new URL(location.href).searchParams.get('scenario_id')===scenario
  const visible=element=>{
    const bounds=element.getBoundingClientRect(),style=getComputedStyle(element)
    return bounds.width>0 && bounds.height>0 && style.visibility!=='hidden' && style.display!=='none'
  }
  const all=[...document.querySelectorAll('ada-desktop [data-webui-widget-id]')].filter(visible)
  const selected=all.filter(el=>!wantedIds.length || wantedIds.includes(el.getAttribute('data-webui-widget-id')))
  const widgets=selected.slice(0,64).map(el=>({
    id:el.getAttribute('data-webui-widget-id'),render:el.getAttribute('data-webui-render-state'),
    dataKind:el.getAttribute('data-webui-data-kind'),dataState:el.getAttribute('data-webui-data-state'),
    hasValue:el.getAttribute('data-webui-data-has-value')==='true',
  }))
  const runtime=widgets.filter(widget=>widget.dataKind && widget.dataKind!=='static')
  const requiredPresent=wantedIds.every(id=>widgets.some(widget=>widget.id===id))
  const rendererReady=current && widgets.length>0 && selected.length===widgets.length && requiredPresent &&
    widgets.every(widget=>widget.render==='ready')
  const currentDataReady=runtime.length>0 && runtime.every(widget=>widget.dataState==='ready' && widget.hasValue)
  const retainedDataUsable=runtime.length>0 && runtime.every(widget=>['ready','refreshing'].includes(widget.dataState) && widget.hasValue)
  const snapshot={current,visibleHosts:all.length,targetHosts:selected.length,requiredPresent,widgets,
    rendererReady,runtimeDataSources:runtime.length,currentDataReady,retainedDataUsable,
    state:!current?'target_lost':!rendererReady?'renderer_incomplete':
      !runtime.length?'renderer_only':currentDataReady?'current_data_ready':'data_incomplete'}
  const input = window.__adaosE2eSwitchInput
  if (current && input?.scenario === scenario) snapshot.switchInput = {...input, observationMs:performance.now()}
  return requireReady && !['renderer_only','current_data_ready'].includes(snapshot.state) ? false : snapshot
}

async function capturePresentation(input,started) {
  const snapshot=await page.evaluate(presentationSnapshot,input)
  return {snapshot,observedMs:performance.now()-started}
}

async function observePresentation(scenario,wantedIds,started,initial=null) {
  const input={scenario,wantedIds}
  const first=initial||await capturePresentation(input,started)
  let final=first,timedOut=false
  if(qualifyPresentation && !['renderer_only','current_data_ready'].includes(first.snapshot.state)) {
    try {
      // Same production host predicate, entirely in the Client. No extra
      // Core reads or replay of the navigation effect.
      const handle=await page.waitForFunction(presentationSnapshot,{...input,requireReady:true},{timeout:12000})
      try { final={snapshot:await handle.jsonValue(),observedMs:performance.now()-started} }
      finally { await handle.dispose() }
    } catch {
      timedOut=true
      final=await capturePresentation(input,started)
    }
  }
  return {first:first.snapshot,final:final.snapshot,atFirstObservationMs:first.observedMs,
    observationMs:final.observedMs,timedOut,
    currentDataReadyMs:final.snapshot.state==='current_data_ready'?final.observedMs:null}
}

async function visibleTarget(scenario, wantedIds) {
  await page.waitForFunction(({scenario,wantedIds})=>{
    const button=document.querySelector('ada-application-switcher .scenario-badge')
    if(button?.getAttribute('data-scenario-id')!==scenario ||
       new URL(location.href).searchParams.get('scenario_id')!==scenario) return false
    const visible=Array.from(document.querySelectorAll('ada-desktop [data-webui-widget-id]')).filter(el=>{
      const bounds=el.getBoundingClientRect(), style=getComputedStyle(el)
      return bounds.width>0 && bounds.height>0 && style.visibility!=='hidden' && style.display!=='none'
    })
    return wantedIds.length ? visible.some(el=>wantedIds.includes(el.getAttribute('data-webui-widget-id'))) : visible.length>0
  },{scenario,wantedIds},{timeout:60000})
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))))
}

function observeOpenWireTiming(row, clickStarted) {
  const first=row.openIntents?.[0]
  if(!first)return
  const ack=first.ack
  // ACK and background materialization can overlap. Preserve the signed
  // paint-minus-ACK interval rather than summing them as serial phases.
  row.openWireTiming={firstWireFromClickMs:first.observedAtMs-clickStarted,
    firstAckFromWireMs:ack?ack.observedAtMs-first.observedAtMs:null,
    firstAckFromClickMs:ack?ack.observedAtMs-clickStarted:null,
    visibleMinusAckMs:ack?clickStarted+row.visibleTargetMs-ack.observedAtMs:null,
    coreSwitchMs:ack?.coreSwitchTimings?.total??null}
}

async function switchTo(target, warmup, index) {
  const row = {index,warmup,target:target.scenario_id,startedAt:new Date().toISOString()}
  report.samples.push(row)
  try {
    const oldScenario=await badge.getAttribute('data-scenario-id')
    assert.notEqual(oldScenario,target.scenario_id,'no-op is not a switch')
    await menu.waitFor({state:'hidden',timeout:10000})
    const menuStarted=performance.now()
    const menuResponse = requireBoundRuntime ? page.waitForResponse(async response=>{
      if (!isSwitchRead(response.request()) || !response.ok()) return false
      const body=await response.json().catch(()=>null)
      return body?.state==='ready' && body?.webspace_id===room
    },{timeout:20000}) : null
    // Observe the actual ready response rendered by the Client, without an
    // extra Core read. Retained changing responses stay in switchReads.
    menuResponse?.catch(()=>{})
    await badge.click()
    const entry=menu.locator('.switch-entry[data-scenario-id='+cssId(target.scenario_id)+']')
    await entry.waitFor({state:'visible',timeout:20000})
    row.menuReadyMs=performance.now()-menuStarted
    if (menuResponse) {
      const response = await menuResponse
      assert.ok(response.ok(),'menu observation HTTP '+response.status())
      const observed = await response.json()
      assert.equal(observed.runtime_authority_precondition,'application_runtime_authority.v1')
      const exact = observed.entries?.find(entry=>entry.scenario_id===target.scenario_id)
      assert.equal(exact?.application_id,target.application_id)
      assert.equal(exact?.release_digest,target.release_digest)
      assert.equal(exact?.runtime_authority_digest,target.runtime_authority_digest)
      row.menuRuntimeAuthorityDigest=exact.runtime_authority_digest
      const carrier=switchReadRows.get(response.request())
      if(carrier)row.menuWireTiming={requestFromClickMs:carrier.started-menuStarted,
        responseFromRequestMs:Number.isFinite(carrier.responseAtMs)?carrier.responseAtMs-carrier.started:null,
        visibleMinusResponseMs:Number.isFinite(carrier.responseAtMs)?menuStarted+row.menuReadyMs-carrier.responseAtMs:null,
        finishedFromRequestMs:carrier.durationMs??null}
    }
    row.viewState=await entry.getAttribute('data-view-state')
    row.executionState=await entry.getAttribute('data-execution-state')
    const bounds=await menu.boundingBox()
    row.menuBounds=bounds
    assert.ok(bounds && bounds.x>=-1 && bounds.y>=-1 &&
      bounds.x+bounds.width<=viewport.width+1 && bounds.y+bounds.height<=viewport.height+1,
      'switch affordance is outside the actual viewport')
    assert.ok(await entry.isEnabled(),'target is not selectable')
    const wanted=(ids.get(target.scenario_id)||[]).filter(id=>!(ids.get(oldScenario)||[]).includes(id))
    if (!warmup) assert.ok(wanted.length,'no target-specific visible widget witness')
    const started=performance.now()
    await entry.click()
    row.clickActionCompletedMs=performance.now()-started
    await visibleTarget(target.scenario_id,wanted)
    row.visibleTargetMs=performance.now()-started
    // Observe the first visible target while the canonical command settles.
    const firstPresentation=capturePresentation({scenario:target.scenario_id,wantedIds:wanted},started)
    firstPresentation.catch(()=>{})
    // The URL/paint can settle just before the user's command promise
    // closes its dropdown. Do not toggle that still-open dropdown again.
    await menu.waitFor({state:'hidden',timeout:10000})
    row.selectionSettledMs=performance.now()-started
    row.presentation=await observePresentation(target.scenario_id,wanted,started,await firstPresentation)
    const input=row.presentation.final.switchInput
    assert.ok(input?.sequence>lastSwitchInputSequence && input.inputMs<=input.dispatchMs &&
      input.dispatchMs<=input.observationMs, 'Expected a new trusted click in the selected browser document')
    lastSwitchInputSequence=input.sequence
    row.browserInputTiming={inputDispatchMs:input.dispatchMs-input.inputMs,
      currentDataReadyMs:row.presentation.final.state==='current_data_ready'?input.observationMs-input.inputMs:null}
    row.widgetIds=await visibleWidgetIds()
    if (warmup) ids.set(target.scenario_id,row.widgetIds)
    const observation=await materialization()
    const convergence=observation.convergence||{}
    const identity=convergence.identity||{}
    assert.equal(observation.materialization?.ready,true)
    assert.equal(observation.materialization?.current_scenario,target.scenario_id)
    assert.equal(observation.rebuild?.status,'ready')
    assert.equal(convergence.navigation_id,observation.rebuild?.request_id)
    assert.ok(convergence.navigation_id,'exact owner navigation receipt missing')
    assert.equal(identity.application_id,target.application_id)
    assert.equal(identity.application_release_digest,target.release_digest)
    if (target.runtime_authority_digest !== undefined)
      assert.equal(identity.runtime_authority_digest,target.runtime_authority_digest,
        'exact runtime authority changed across the measured switch')
    row.navigationId=convergence.navigation_id
    row.releaseDigest=identity.application_release_digest
    row.runtimeAuthorityDigest=identity.runtime_authority_digest || null
    if (requireBoundRuntime) {
      const intents = openIntents.get(convergence.navigation_id) || []
      assert.ok(intents.length,'actual exact Open wire not observed')
      assert.ok(intents.every(intent=>intent.scenario_id===target.scenario_id &&
        intent.expected_application_id===target.application_id && intent.expected_release_digest===target.release_digest &&
        intent.expected_runtime_authority_digest===target.runtime_authority_digest),'actual Open intent changed')
      assert.equal(observation.rebuild?.runtime_authority_digest,target.runtime_authority_digest,'bound owner receipt missing')
      row.openIntents=intents
      observeOpenWireTiming(row,started)
      row.boundRuntimeAuthorityDigest=observation.rebuild.runtime_authority_digest
      openIntents.delete(convergence.navigation_id)
    }
    if (finishProviderWire) row.generation=observation.convergence?.generation
    row.resolver=observation.rebuild?.resolver
      ? Object.fromEntries(['source','cache_hit','core_cache_hit','materialization_cache_source']
          .filter(key=>key in observation.rebuild.resolver).map(key=>[key,observation.rebuild.resolver[key]])) : {}
    row.coreTimings=observation.rebuild?.timings_ms
    row.liveRoomTimings=observation.rebuild?.live_room_refresh?.phase_timings_ms
    const live=observation.rebuild?.live_room_refresh
    const ownerApply=live?.materialized_payload
    row.liveOwnerApply={
      mode:live?.mode||null,roomPresent:live?.room_present??null,
      phaseTimings:ownerApply?.phase_timings_ms,
      semanticTimings:ownerApply?.semantic_timings_ms,
      replayTimings:ownerApply?.ydoc_timings_ms,
      updateLogCommitted:ownerApply?.update_log_committed??null,
      overlayState:ownerApply?.overlay_persistence?.state||null,
    }
    row.liveUpdateBytes=observation.rebuild?.live_room_refresh?.materialized_payload_update_bytes ??
      observation.rebuild?.live_room_refresh?.materialized_payload?.broadcast_update_bytes ??
      observation.rebuild?.live_room_refresh?.materialized_payload?.update_bytes
    row.branchApplyModes=observation.rebuild?.live_room_refresh?.materialized_payload?.apply_summary?.branch_apply_modes ||
      observation.rebuild?.apply_summary?.branch_apply_modes
    row.projectionRetentionScope=observation.rebuild?.live_room_refresh?.materialized_payload?.apply_summary?.projection_retention_scope ||
      observation.rebuild?.apply_summary?.projection_retention_scope || null
    row.componentUpdateAttention=await page.locator(compact
      ? '.mobile-header-toggle.has-component-updates'
      : '.component-updates-btn.has-unread').isVisible()
    assert.ok(!(await page.locator('.component-updates-backdrop').isVisible()),
      'an unsolicited update review interrupted ordinary navigation')
    row.ready=true
    console.log(JSON.stringify({index,warmup,target:row.target,view:row.viewState,
      menuMs:Math.round(row.menuReadyMs),visibleTargetMs:Math.round(row.visibleTargetMs),
      payloadSource:row.resolver.materialization_cache_source||null}))
  } catch(error) {
    row.ready=false
    row.errorType=error?.name||'Error'
    row.error=String(error?.message||'').slice(0,300)
    if (requireBoundRuntime) {
      row.openIntentsAtFailure=[...openIntents.entries()].filter(([,intents])=>intents.some(intent=>intent.scenario_id===target.scenario_id))
        .map(([navigationId,intents])=>({navigationId,intents}))
      try {
        const current=await materialization()
        row.ownerAtFailure={scenario_id:current.materialization?.current_scenario,ready:current.materialization?.ready,
          request_id:current.rebuild?.request_id,status:current.rebuild?.status,pending:current.rebuild?.pending,
          error:current.rebuild?.error,runtimeAuthorityDigest:current.rebuild?.runtime_authority_digest,
          navigationId:current.convergence?.navigation_id,generation:current.convergence?.generation,
          observedAuthority:current.convergence?.identity?.runtime_authority_digest}
      } catch { row.ownerAtFailure={unavailable:true} }
    }
    // Keep actionability findings without recording inspected DOM text (which
    // can be Application data). A badge click blocked by another UI element
    // is a different failure from an unavailable Core observation.
    const message=String(error?.message||'')
    row.actionability={
      intercepted:/intercepts pointer events/i.test(message),
      unstable:/not stable/i.test(message),
      detached:/detached/i.test(message),
      hidden:/not visible/i.test(message),
      disabled:/not enabled/i.test(message),
      outsideViewport:/outside of the viewport/i.test(message),
    }
    try {
      row.menuEvidence={
        expanded:await badge.getAttribute('aria-expanded',{timeout:2000}),
        visible:await menu.isVisible(),
        entries:await menu.locator('.switch-entry').count(),
        // These are fixed switcher status/error strings, not Application data.
        status:(await menu.locator('.switch-status,.switch-error').allTextContents()).slice(0,4),
      }
      row.badgeEvidence=await page.evaluate(()=>{
        const button=document.querySelector('ada-application-switcher .scenario-badge')
        if (!button) return {present:false}
        const box=button.getBoundingClientRect()
        const style=getComputedStyle(button)
        const center={x:box.x+box.width/2,y:box.y+box.height/2}
        const stack=document.elementsFromPoint(center.x,center.y).slice(0,8).map(element=>({
          tag:element.tagName.toLowerCase(),
          classes:[...element.classList].slice(0,8),
          isBadge:element===button||button.contains(element),
        }))
        return {present:true,box:{x:box.x,y:box.y,width:box.width,height:box.height},
          visibility:style.visibility,pointerEvents:style.pointerEvents,stack,
          visibleModalCount:document.querySelectorAll('ion-modal:not(.overlay-hidden),tui-dialog').length}
      })
    } catch { row.menuEvidence={unavailable:true} }
    throw error
  } finally {
    await checkpoint()
  }
}

async function probeCommittedTransportRepublish(target) {
  const before=(await materialization()).convergence
  assert.ok(before?.complete && before.generation && before.navigation_id)
  assert.equal(before.scenario_id,target.scenario_id)
  const started=performance.now()
  const response=await fetch(api+'/api/node/yjs/webspaces/'+encodeURIComponent(room)+'/materialization/repair',{
    method:'POST',headers:{'X-AdaOS-Token':token,'Content-Type':'application/json'},
    signal:AbortSignal.timeout(30000),
    body:JSON.stringify({expected_scenario:target.scenario_id,generation:before.generation,
      client_id:'e2e-rcp-'+room,request_source:'rcp.transport_republish_qualification'}),
  })
  assert.ok(response.ok,'repair observation HTTP '+response.status)
  const result=await response.json()
  const after=(await materialization()).convergence
  const delivery=result.repair?.materialized_payload
  report.transportRepublish={
    elapsedMs:performance.now()-started,ok:result.ok,error:result.error||null,
    beforeGeneration:before.generation,afterGeneration:after?.generation,
    beforeNavigation:before.navigation_id,afterNavigation:after?.navigation_id,
    transportRepublish:delivery?.transport_republish===true,
    directClients:result.direct_client_broadcast_count,failedClients:result.direct_client_broadcast_failed,
    fullStateBytes:result.full_state_update_bytes,repairBytes:result.repair?.repair_bytes,
    repairPersisted:result.repair?.repair_persisted,fallbackRepair:result.repair?.fallback_repair,
    applicationConfirmed:result.application_confirmed,
  }
  await checkpoint()
  assert.equal(result.ok,true,'committed transport republish unavailable')
  assert.equal(delivery?.transport_republish,true)
  assert.ok(result.direct_client_broadcast_count>0 && result.full_state_update_bytes>0)
  assert.equal(result.repair?.repair_bytes,0)
  assert.equal(result.repair?.repair_persisted,false)
  assert.equal(result.repair?.fallback_repair,false)
  assert.equal(result.application_confirmed,false)
  for(const field of ['generation','navigation_id','payload_hash','scenario_id']) assert.equal(after?.[field],before[field])
  await visibleTarget(target.scenario_id,ids.get(target.scenario_id)||[])
}

async function probeColdLauncher(target) {
  const row={index:0,warmup:false,target:target.scenario_id,startedAt:new Date().toISOString(),
    viewState:'cold_launcher',executionState:'unobserved'}
  report.samples.push(row)
  try {
    const oldIds=await visibleWidgetIds()
    const tile=page.locator('ada-desktop [data-collection-item-id='+cssId('scenario:'+target.scenario_id)+']')
    const launcherStarted=performance.now()
    await tile.waitFor({state:'visible',timeout:30000})
    assert.equal(await tile.count(),1,'the exact local Home launcher is ambiguous')
    await tile.scrollIntoViewIfNeeded()
    row.launcherReadyMs=performance.now()-launcherStarted
    const bounds=await tile.boundingBox()
    assert.ok(bounds && bounds.x>=-1 && bounds.y>=-1 &&
      bounds.x+bounds.width<=viewport.width+1 && bounds.y+bounds.height<=viewport.height+1,
      'Home launcher is outside the actual viewport')
    row.launcherBounds=bounds
    const started=performance.now()
    await tile.click()
    row.clickActionCompletedMs=performance.now()-started
    await page.waitForFunction(({scenario,oldIds})=>{
      const el=document.querySelector('ada-application-switcher .scenario-badge')
      if(el?.getAttribute('data-scenario-id')!==scenario ||
          new URL(location.href).searchParams.get('scenario_id')!==scenario) return false
      return [...document.querySelectorAll('ada-desktop [data-webui-widget-id]')].some(widget=>{
        const box=widget.getBoundingClientRect(),style=getComputedStyle(widget)
        return box.width>0 && box.height>0 && style.visibility!=='hidden' && style.display!=='none' &&
          !oldIds.includes(widget.getAttribute('data-webui-widget-id'))
      })
    },{scenario:target.scenario_id,oldIds},{timeout:60000})
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))))
    row.visibleTargetMs=performance.now()-started
    const wanted=(await visibleWidgetIds()).filter(id=>!oldIds.includes(id))
    assert.ok(wanted.length,'cold launch needs observable target-specific widgets')
    row.widgetIds=wanted
    row.presentation=await observePresentation(target.scenario_id,wanted,started)
    const observed=await materialization()
    const convergence=observed.convergence||{},identity=convergence.identity||{}
    assert.equal(observed.materialization?.ready,true)
    assert.equal(observed.materialization?.current_scenario,target.scenario_id)
    assert.equal(observed.rebuild?.status,'ready')
    assert.equal(convergence.navigation_id,observed.rebuild?.request_id)
    assert.equal(identity.application_id,target.application_id)
    assert.equal(identity.application_release_digest,target.release_digest)
    assert.ok(convergence.navigation_id && convergence.generation,'exact owner publication is absent')
    row.navigationId=convergence.navigation_id
    row.generation=convergence.generation
    row.releaseDigest=identity.application_release_digest
    row.runtimeAuthorityDigest=identity.runtime_authority_digest||null
    row.openIntents=openIntents.get(row.navigationId)||[]
    observeOpenWireTiming(row,started)
    row.observedReleaseBoundWire=row.openIntents.length>0 && row.openIntents.every(intent=>
      intent.expected_application_id===target.application_id &&
      intent.expected_release_digest===target.release_digest)
    row.observedLogicalBoundWire=row.observedReleaseBoundWire && typeof target.runtime_authority_digest==='string' &&
      row.openIntents.every(intent=>intent.expected_runtime_authority_digest===target.runtime_authority_digest)
    // Distinguish an exact eventual owner result, a bound Open, and the
    // actual passive addressed observation that preceded the Open. The
    // driver does not synthesize any of these browser requests.
    row.launcherReads=report.launcherReads.filter(read=>read.started>=started)
    const firstOpenMs=Math.min(...row.openIntents.map(intent=>intent.observedAtMs))
    row.observedLauncherReadBeforeOpen=row.observedLogicalBoundWire && row.launcherReads.some(read=>
      read.responseAtMs<=firstOpenMs && read.http===200 && read.scenario_id===target.scenario_id &&
      read.expected_application_id===target.application_id && read.expected_release_digest===target.release_digest &&
      read.observed_schema==='adaos.webspace.application_launcher.v1' && read.observed_webspace_id===room &&
      read.observed_scenario_id===target.scenario_id && read.observed_state==='ready' &&
      read.observed_open_precondition==='application_runtime_authority.v1' && read.observed_placement_state==='logical' &&
      read.observed_application_id===target.application_id && read.observed_release_digest===target.release_digest &&
      read.observed_runtime_authority_digest===target.runtime_authority_digest)
    if (target.runtime_authority_digest !== undefined) {
      assert.equal(row.openIntents.length,1,'expected exactly one bound cold Open')
      assert.ok(row.observedLauncherReadBeforeOpen,'cold Home did not observe the expected logical launcher before Open')
    }
    row.ready=true
  } catch(error) {
    row.ready=false
    row.errorType=error?.name||'Error'
    row.error=String(error?.message||'').slice(0,300)
    throw error
  } finally {
    await checkpoint()
  }
}

try {
  const initialStarted=performance.now()
  await page.goto(client+'/?webspace_id='+encodeURIComponent(room)+'&scenario_id='+encodeURIComponent(initialScenario),
    {waitUntil:'domcontentloaded',timeout:60000})
  await visibleTarget(initialScenario,[])
  report.initialAttach={profile:coldLauncherProbe?'fresh_client_home':'fresh_client_prepared_core',
    visibleTargetMs:performance.now()-initialStarted,
    presentation:await observePresentation(initialScenario,[],initialStarted)}
  ids.set(initialScenario,await visibleWidgetIds())
  if (coldLauncherProbe) {
    await probeColdLauncher(cases[0])
  } else {
    const first=cases.find(entry=>entry.scenario_id!==initialScenario)
    const second=cases.find(entry=>entry.scenario_id===initialScenario)
    let index=0
    for(let i=0;i<warmupPairs+pairs;i++) {
      await switchTo(first,i<warmupPairs,index++)
      await switchTo(second,i<warmupPairs,index++)
      if(transportRepublishProbe && i===warmupPairs-1) await probeCommittedTransportRepublish(second)
    }
  }
  // Verify that a real background notice stays reachable on a phone
  // without acknowledging/dismissing any user's update or review.
  if (compact && await page.locator('.mobile-header-toggle.has-component-updates').isVisible()) {
    const toggle=page.locator('.mobile-header-toggle')
    if (await toggle.getAttribute('aria-expanded')!=='true') await toggle.click()
    const shortcut=page.locator('.mobile-component-updates-btn')
    await shortcut.waitFor({state:'visible',timeout:5000})
    const bounds=await shortcut.boundingBox()
    assert.ok(bounds && bounds.x>=-1 && bounds.y>=-1 &&
      bounds.x+bounds.width<=viewport.width+1 && bounds.y+bounds.height<=viewport.height+1,
      'compact update shortcut is outside the viewport')
    report.compactUpdateShortcut={visible:true,bounds}
    await toggle.click()
  }
  const final=await core('/api/ping')
  assert.equal(final.runtime?.runtime_instance_id,report.runtimeInstanceId,'Core restarted during the cohort')
  assert.equal(final.runtime?.source?.commit,report.runtime?.commit,'Core source changed during the cohort')
  report.ok=true
} catch(error) {
  report.ok=false
  report.failure={type:error?.name||'Error',message:String(error?.message||'').slice(0,300)}
  console.error(report.failure.type, report.failure.message)
} finally {
  if (finishProviderWire) report.exactProviderWire=await finishProviderWire(report.samples)
  const groups={}
  for(const sample of report.samples.filter(row=>row.ready && !row.warmup)) {
    const key=[sample.target,sample.viewState,sample.resolver?.materialization_cache_source||'unobserved',
      sample.projectionRetentionScope||'unobserved'].join(':')
    ;(groups[key]??=[]).push(sample)
  }
  const distribution=values=>{
    values=values.filter(Number.isFinite)
    if (!values.length) return {n:0}
    values.sort((a,b)=>a-b)
    const at=q=>Math.round(values[Math.ceil(values.length*q)-1]*1000)/1000
    return {n:values.length,p50:at(.5),p95:at(.95),p99:at(.99),max:at(1)}
  }
  report.cohorts=Object.entries(groups).map(([profile,rows])=>({
    profile,n:rows.length,
    visibleTargetMs:distribution(rows.map(row=>row.visibleTargetMs)),
    menuReadyMs:distribution(rows.map(row=>row.menuReadyMs)),
    menuRequestFromClickMs:distribution(rows.map(row=>row.menuWireTiming?.requestFromClickMs)),
    menuResponseFromRequestMs:distribution(rows.map(row=>row.menuWireTiming?.responseFromRequestMs)),
    menuVisibleMinusResponseMs:distribution(rows.map(row=>row.menuWireTiming?.visibleMinusResponseMs)),
    firstOpenWireFromClickMs:distribution(rows.map(row=>row.openWireTiming?.firstWireFromClickMs)),
    firstOpenAckFromWireMs:distribution(rows.map(row=>row.openWireTiming?.firstAckFromWireMs)),
    visibleMinusOpenAckMs:distribution(rows.map(row=>row.openWireTiming?.visibleMinusAckMs)),
    coreSwitchAdmissionMs:distribution(rows.map(row=>row.openWireTiming?.coreSwitchMs)),
    selectionSettledMs:distribution(rows.map(row=>row.selectionSettledMs)),
    liveUpdateBytes:distribution(rows.map(row=>row.liveUpdateBytes)),
    currentDataReadyMs:distribution(rows.map(row=>row.presentation?.currentDataReadyMs)),
    browserInputDispatchMs:distribution(rows.map(row=>row.browserInputTiming?.inputDispatchMs)),
    browserInputToCurrentDataReadyMs:distribution(rows.map(row=>row.browserInputTiming?.currentDataReadyMs)),
    presentationStates:Object.fromEntries([...new Set(rows.map(row=>row.presentation?.final?.state||'unobserved'))]
      .map(state=>[state,rows.filter(row=>(row.presentation?.final?.state||'unobserved')===state).length])),
  }))
  report.presentationQualification=switchPresentationQualification(
    report.samples, report.expectedMeasuredSamples, qualifyPresentation)
  if (report.ok && qualifyPresentation && !report.presentationQualification.complete) {
    report.ok=false
    report.failure={type:'PresentationQualificationIncomplete',
      message:`Only ${report.presentationQualification.currentDataReady}/${report.expectedMeasuredSamples} measured presentations had current data`}
    console.error(report.failure.type, report.failure.message)
  }
  if (maxWarmUsefulDataP95Ms !== null) {
    const gate = warmUsefulDataQualification(report.samples, report.expectedMeasuredSamples, maxWarmUsefulDataP95Ms)
    report.warmUsefulDataQualification = gate
    if (report.ok && !gate.passed) {
      report.ok = false
      report.failure = {type: 'WarmUsefulDataQualificationFailed',
        message: gate.p95Ms === null ? `Only ${gate.timed}/${gate.expected} switches had trusted current-data timing`
          : `Current-data p95 ${gate.p95Ms.toFixed(3)} ms exceeded ${gate.thresholdMs} ms`}
      console.error(report.failure.type, report.failure.message)
    }
  }
  report.finishedAt=new Date().toISOString()
  await checkpoint()
  await browser.close()
}
process.exitCode=report.ok?0:1
