/** Read-only data-source qualification on a task-owned local Builder host. */
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import path from 'node:path'
import {performance} from 'node:perf_hooks'
import {chromium} from './node_modules/playwright/index.mjs'

const api=process.env.ADAOS_E2E_API
const client=process.env.ADAOS_E2E_CLIENT
const token=process.env.ADAOS_E2E_HUB_TOKEN
const room=process.env.ADAOS_E2E_WEBSPACE
const subnet=process.env.ADAOS_E2E_SUBNET_ID
const expectedRelease=process.env.ADAOS_E2E_BUILDER_RELEASE
const expectedCore=process.env.ADAOS_E2E_CORE_SHA
const output=path.resolve(process.env.ADAOS_E2E_ARTIFACT_DIR)
const local=value=>['localhost','127.0.0.1','[::1]'].includes(new URL(value).hostname)
assert.ok(local(api)&&local(client)&&room?.startsWith('desktop-codex-')&&token&&subnet)
assert.match(expectedRelease,/^sha256:[0-9a-f]{64}$/)
assert.match(expectedCore,/^[0-9a-f]{40}$/)
const relative=path.relative(await fs.realpath('e2e/artifacts'),await fs.realpath(output))
assert.ok(relative&&!relative.startsWith('..'+path.sep)&&relative!=='..'&&!path.isAbsolute(relative))
const core=async suffix=>{
  const res=await fetch(api+suffix,{headers:{'X-AdaOS-Token':token},signal:AbortSignal.timeout(30000)})
  assert.equal(res.status,200)
  return res.json()
}
const materialization=()=>core('/api/node/yjs/webspaces/'+encodeURIComponent(room)+'/materialization?include_runtime=0')
const initial=await materialization()
const initialPing=await core('/api/ping')
assert.equal(initialPing.runtime.source.commit,expectedCore)
assert.equal(initial.materialization.ready,true)
assert.equal(initial.convergence.identity.application_id,'adaos_builder')
assert.equal(initial.convergence.identity.application_release_digest,expectedRelease)
const report={
  schema:'adaos.rcp.builder_project_picker.v1',startedAt:new Date().toISOString(),
  core:expectedCore,client:process.env.ADAOS_E2E_CLIENT_SHA||null,
  runtimeInstance:initialPing.runtime.runtime_instance_id,
  room,release:expectedRelease,samples:[],ok:false,
}
const save=()=>fs.writeFile(path.join(output,'builder-project-picker.json'),JSON.stringify(report,null,2)+'\n')
const browser=await chromium.launch({headless:true,...(process.env.CHROME_BIN?{executablePath:process.env.CHROME_BIN}:{})})
try{
  for(const [layout,viewport] of [['wide',{width:1440,height:900}],['compact',{width:390,height:844}]]){
    const sample={layout,viewport,reads:[],errors:[],ok:false}
    report.samples.push(sample)
    const context=await browser.newContext({viewport,serviceWorkers:'block'})
    await context.addInitScript(({api,token,room,subnet})=>{
      window.__ADAOS_BASE__=api; window.__ADAOS_TOKEN__=token
      window.__ADAOS_FIXED_RUNTIME_BASE__=api
      for(const [key,value] of Object.entries({
        adaos_device_id:'e2e-builder-picker-'+room,adaos_webspace_id:room,
        adaos_hub_base:api,adaos_local_hub_base:api,adaos_try_local_hub:'1',adaos_hub_token:token,
        adaos_local_subnet_id:subnet,adaos_selected_zone:'lo',adaos_last_used_zone:'lo',adaos_lang:'en',
      }))localStorage.setItem(key,value)
    },{api,token,room,subnet})
    const page=await context.newPage()
    await page.route('**/*',route=>/^(data|blob|about):/.test(route.request().url())||local(route.request().url())?route.continue():route.abort())
    await page.routeWebSocket(url=>!local(url.href),route=>route.close({code:1008,reason:'outside local qualification'}))
    page.on('pageerror',error=>sample.errors.push({type:error.name||'Error'}))
    const pending=[]
    page.on('response',response=>{
      if(!new URL(response.url()).pathname.endsWith('/tools/call'))return
      const req=response.request().postDataJSON()||{}
      if(!String(req.tool).startsWith('builder_sdk_control_skill:'))return
      pending.push((async()=>{
        const value=await response.json().catch(()=>({}))
        const detail=value.detail||{}
        sample.reads.push({
          tool:req.tool,status:response.status(),code:detail.code||detail.error||null,
          exactContext:typeof req.invocation_context_ref==='string',
          accepted:value.attempt?.accepted??null,outcome:value.attempt?.outcome??null,
          resultCount:Array.isArray(value.result)?value.result.length:null,
        })
      })())
    })
    try{
      const start=performance.now()
      await page.goto(client+'/?webspace_id='+encodeURIComponent(room)+'&scenario_id=builder',
        {waitUntil:'domcontentloaded',timeout:60000})
      const header=page.locator('[data-webui-widget-id="design-workbench-header"]:visible').first()
      await header.waitFor({state:'visible',timeout:60000})
      sample.headerMs=Math.round(performance.now()-start)
      const table=page.locator('[data-webui-widget-id="project-picker-table"]:visible').last()
      const pickStart=performance.now()
      if(!await table.isVisible()){
        let action=header.locator('[data-command-id="applications"]:visible').first()
        if(!await action.isVisible()){
          await header.locator('.auto-overflow__more:visible').click()
          action=page.locator('[role="menuitem"][data-command-id="applications"]:visible').first()
        }
        await action.click({timeout:20000})
      }
      await table.waitFor({state:'visible',timeout:30000})
      sample.modalMs=Math.round(performance.now()-pickStart)
      await table.locator('tr[data-record-id]').first().waitFor({state:'visible',timeout:60000})
      sample.rowsMs=Math.round(performance.now()-pickStart)
      sample.rows=await table.locator('tr[data-record-id]').count()
      sample.renderer=await table.getAttribute('data-webui-render-state')
      sample.dataState=await table.getAttribute('data-webui-data-state')
      sample.hasValue=await table.getAttribute('data-webui-data-has-value')
      await Promise.allSettled(pending)
      const catalog=sample.reads.filter(row=>row.tool==='builder_sdk_control_skill:list_projects')
      sample.ok=sample.rows>0&&catalog.some(row=>row.status===200&&row.exactContext&&row.accepted&&row.outcome==='completed'&&row.resultCount>0)
        &&!catalog.some(row=>row.status===403)&&sample.errors.length===0
    }catch(error){
      sample.errorType=error.name||'Error'
      await Promise.allSettled(pending)
    }finally{
      await context.close()
      await save()
      console.log(JSON.stringify({layout,ok:sample.ok,rows:sample.rows,rowsMs:sample.rowsMs,reads:sample.reads.length}))
    }
  }
  const after=await materialization()
  const ping=await core('/api/ping')
  report.sameRuntime=ping.runtime.runtime_instance_id===report.runtimeInstance
  report.sameRelease=after.convergence.identity.application_id==='adaos_builder'
    &&after.convergence.identity.application_release_digest===expectedRelease
  report.ok=report.samples.length===2&&report.samples.every(item=>item.ok)&&report.sameRuntime&&report.sameRelease
}finally{
  await browser.close()
  await save()
}
if(!report.ok)process.exitCode=1
