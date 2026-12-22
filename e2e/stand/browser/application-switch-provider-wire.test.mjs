import test from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { observeSwitchProviderWire } from './application-switch-provider-wire.mjs'

const origin = 'http://127.0.0.1:8777'
const room = 'desktop-codex-test'
const issue = '/api/node/yjs/webspaces/' + room + '/invocation-context'
const tool = '/api/tools/call'
const expected = {scenario_id:'test-scenario', application_id:'test-app', release_digest:'expected'}
const fixture = {origins:[origin],room,cases:[expected]}
function request(path, body, base = origin, method = 'POST') {
  return {url:()=>base+path, method:()=>method, postData:()=>JSON.stringify(body)}
}
function response(req, status, body, headers = {}) {
  return {request:()=>req,status:()=>status,headers:()=>headers,json:async()=>body}
}

test('wire observations distinguish exact pending issues and unbound calls without disclosing data', async () => {
  const page = new EventEmitter()
  const finish = observeSwitchProviderWire(page, fixture)
  const current = {webspace_id:room, scenario_id:expected.scenario_id, application_id:expected.application_id,
    application_release_digest:expected.release_digest, projection_generation:'current'}
  const previous = {...current, application_id:'another-app', projection_generation:'unconfirmed-private'}
  const issueRequest = request(issue, current)
  const readyIssue = request(issue, current)
  const unbound = request(tool, {tool:'private-tool', context:previous, arguments:{value:'private-data'}})
  const exact = request(tool, {context:current, invocation_context_ref:'private-launch'})
  const errorHeaders = {'content-length':'133','content-type':'application/json'}
  page.emit('request', issueRequest)
  page.emit('response', response(issueRequest, 409, {detail:{
    code:'context_stale', reason:'materialization_rebuilding', technical_detail:'private-detail',
  }}, {...errorHeaders, 'server-timing':'ingress;dur=47, attachment;dur=10, publication-wait;dur=450, total;dur=500'}))
  page.emit('request', readyIssue)
  page.emit('response', response(readyIssue, 200, {}, {
    'server-timing':'control-queue;dur=2, principal;dur=8.5, principal-store;dur=1, principal-facts;dur=2, ' +
      'principal-desktop;dur=3, principal-subject;dur=1.5, authority;dur=26, publication-wait;dur=67, ' +
      'launch-surface;dur=1.2, launch-surface-recheck;dur=0.3, native-channel;dur=2, launcher-package;dur=1.1, ' +
      'release-source;dur=2.2, release-interface;dur=11, runtime-admission;dur=2.1, private-source;dur=7, total;dur=104',
  }))
  page.emit('request', unbound)
  page.emit('response', response(unbound, 403, {detail:{
    error:'application_context_invalid', reason:'private-reason',
  }}, errorHeaders))
  page.emit('request', exact)
  page.emit('response', response(exact, 200, {result:'private-result'}, {
    'x-adaos-invocation-id':'private-invocation',
    'server-timing':'runtime-selection;dur=40, selection-worker-queue;dur=2, selection-desktop-principal;dur=2.1, ' +
      'selection-launch;dur=8.9, selection-component;dur=9, selection-runtime;dur=6, selection-prepare-binding;dur=7.8, ' +
      'application-projection;dur=2.2, invocation-setup;dur=9.1, dispatch-queue;dur=2, local-execution;dur=30.2, result-settlement;dur=2, ' +
      'worker-runtime;dur=29.1, worker-release-authority;dur=7.2, worker-slot-verification;dur=2.1, ' +
      'worker-access-verification;dur=5.8, worker-access-desktop;dur=2.4, worker-access-grant-set;dur=2.9, ' +
      'worker-acceptance;dur=0.1, worker-provider-call;dur=3, ' +
      'worker-result-resolution;dur=0.5, ' +
      'skill-dispatch;dur=34.2, secret;desc="private", total;dur=88.3',
  }))
  const report = await finish([{index:7, target:expected.scenario_id, generation:'current', ready:true}])
  assert.equal(report.pendingErrorDetails,0)
  const [waiting, ready, denied, applied] = report.requests
  assert.equal(waiting.sampleIndex,7)
  assert.equal(waiting.reason,'materialization_rebuilding')
  assert.equal(waiting.code,'context_stale')
  assert.deepEqual(waiting.serverTimingMs,{ingress:47,attachment:10,'publication-wait':450,total:500})
  assert.deepEqual(ready.serverTimingMs,{'control-queue':2,principal:8.5,'principal-store':1,'principal-facts':2,
    'principal-desktop':3,'principal-subject':1.5,authority:26,'publication-wait':67,'launch-surface':1.2,
    'launch-surface-recheck':0.3,'native-channel':2,'launcher-package':1.1,'release-source':2.2,'release-interface':11,
    'runtime-admission':2.1,total:104})
  assert.equal(denied.sampleIndex,null)
  assert.equal(denied.appClaim,'different')
  assert.equal(denied.hasBodyLaunchReference,false)
  assert.equal(denied.code,'application_context_invalid')
  assert.equal(denied.reason,undefined)
  assert.equal(applied.sampleIndex,7)
  assert.equal(applied.hasBodyLaunchReference,true)
  assert.equal(applied.hasInvocationReceipt,true)
  assert.deepEqual(applied.serverTimingMs,{'runtime-selection':40,'selection-worker-queue':2,
    'selection-desktop-principal':2.1,'selection-launch':8.9,'selection-component':9,'selection-runtime':6,
    'selection-prepare-binding':7.8,'application-projection':2.2,'invocation-setup':9.1,'dispatch-queue':2,'local-execution':30.2,
    'result-settlement':2,'worker-runtime':29.1,'worker-release-authority':7.2,'worker-slot-verification':2.1,
    'worker-access-verification':5.8,'worker-access-desktop':2.4,'worker-access-grant-set':2.9,
    'worker-acceptance':0.1,'worker-provider-call':3,'worker-result-resolution':0.5,
    'skill-dispatch':34.2,total:88.3})
  assert.doesNotMatch(JSON.stringify(report),/private|another-app/)
  assert.equal(page.listenerCount('request'),0)
})

test('trace enforces origin, task room, target and caps, and does not decode unbounded errors', async () => {
  const page = new EventEmitter()
  const finish = observeSwitchProviderWire(page, {...fixture,maxRows:2})
  const current = {webspace_id:room, scenario_id:expected.scenario_id, projection_generation:'not-committed'}
  for (const candidate of [
    request(tool,{context:current},'http://127.0.0.1:9999'),
    request('/api/node/yjs/webspaces/other/invocation-context',current),
    request(issue,{...current, scenario_id:'other'}),
    request(tool,{context:{...current,webspace_id:'other'}}),
    request(issue,current,origin,'GET'),
  ]) page.emit('request',candidate)
  const oversized = request(issue,current)
  page.emit('request',oversized)
  const error = response(oversized,503,null,{'content-length':'8192','content-type':'application/json'})
  error.json=()=>assert.fail('an oversized response must not be decoded')
  page.emit('response',error)
  const failed = request(tool,{context:current})
  page.emit('request',failed)
  page.emit('requestfailed',failed)
  page.emit('request',request(issue,current))
  const result = await finish([{index:1,target:expected.scenario_id,generation:'not-committed',ready:false}])
  assert.equal(result.overflow,1)
  assert.equal(result.requests.length,2)
  assert.equal(result.requests[0].status,503)
  assert.equal(result.requests[0].code,undefined)
  assert.equal(result.requests[1].transportFailed,true)
  assert.ok(result.requests.every(row => row.sampleIndex === null))
  assert.doesNotMatch(JSON.stringify(result),/not-committed/)
})
