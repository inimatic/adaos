import test from 'node:test'
import assert from 'node:assert/strict'
import {runInNewContext} from 'node:vm'
import {
  missingRequiredData, switchPresentationQualification, switchPresentationSnapshot, warmUsefulDataQualification,
} from './browser-data-readiness.mjs'
test('hidden, absent, static and stale widgets cannot satisfy initial runtime data', () => {
  const required = ['catalog']
  assert.deepEqual(missingRequiredData(required, []), required)
  for (const change of [{kind: 'static'}, {state: 'stale'}, {has_value: 'false'}, {state: 'refreshing', has_value: 'false'}]) {
    assert.deepEqual(missingRequiredData(required, [{id:'catalog',kind:'mcp',state:'ready',has_value:'true',...change}]), required)
  }
  assert.deepEqual(missingRequiredData(required, [{id:'catalog',kind:'mcp',state:'ready',has_value:'true'}]), [])
  assert.deepEqual(missingRequiredData(required, [{id:'catalog',kind:'mcp',state:'refreshing',has_value:'true'}]), [])
  assert.deepEqual(missingRequiredData([], []), [])
})

test('switch qualification does not count paint or warmup as current presentation', () => {
  const current = {ready:true, presentation:{final:{rendererReady:true, state:'current_data_ready'}}}
  const rendererOnly = {ready:true, presentation:{final:{rendererReady:true, state:'renderer_only'}}}
  const warmup = {...current, warmup:true}
  assert.deepEqual(switchPresentationQualification([current, rendererOnly, warmup], 2, true), {
    requested:true, measured:2, rendererReady:2, currentDataReady:1, rendererOnly:1, complete:false,
  })
  assert.equal(switchPresentationQualification([current, warmup], 2, true).complete,false)
  assert.equal(switchPresentationQualification([current, {...current,ready:false}], 2, true).complete,false)
  assert.equal(switchPresentationQualification([current, warmup], 1, false).complete,false)
  assert.equal(switchPresentationQualification([current, warmup], 1, true).complete,true)
})

test('warm p95 uses trusted browser input timing and excludes warmup', () => {
  const current = ms => ({ready:true, presentation:{final:{state:'current_data_ready'}, currentDataReadyMs:10},
    browserInputTiming:{currentDataReadyMs:ms}})
  const measured = [...Array(18).fill(current(700)), current(1000), current(2000)]
  const samples = [{...current(9999), warmup:true}, ...measured]
  assert.deepEqual(warmUsefulDataQualification(samples, 20, 1000), {
    thresholdMs:1000, expected:20, measured:20, timed:20, p95Ms:1000, passed:true,
  })
  assert.equal(warmUsefulDataQualification(samples, 20, 999.999).passed, false)
})

test('warm p95 requires a complete trusted current-data cohort', () => {
  const current = {ready:true, presentation:{final:{state:'current_data_ready'}},
    browserInputTiming:{currentDataReadyMs:500}}
  const rendererOnly = {...current, presentation:{final:{state:'renderer_only'}}}
  assert.equal(warmUsefulDataQualification([current, rendererOnly], 2, 1000).p95Ms, null)
  assert.equal(warmUsefulDataQualification([{...current, browserInputTiming:undefined}], 1, 1000).passed, false)
  assert.equal(warmUsefulDataQualification([current], 2, 1000).passed, false)
})

test('the early browser observation follows one trusted click and distinguishes rendering from data', () => {
  const attributes = {
    'data-webui-widget-id': 'metric', 'data-webui-render-state': 'loading',
    'data-webui-data-kind': 'skill', 'data-webui-data-state': 'stale', 'data-webui-data-has-value': 'true',
  }
  const skill = {
    getAttribute: name => attributes[name],
    getBoundingClientRect: () => ({width:100, height:50}),
  }
  const input = {sequence:4, scenario:'mail', inputMs:100, dispatchMs:101}
  let now = 120
  let menuOpen = true
  const evaluate = runInNewContext(`(${switchPresentationSnapshot.toString()})`, {
    window:{__adaosE2eSwitchInput:input}, URL, location:{href:'http://localhost/?scenario_id=mail'},
    document:{querySelector:() => ({getAttribute:() => 'mail'}),
      querySelectorAll: selector => selector === '.application-switch-menu' && !menuOpen ? [] : [skill]},
    getComputedStyle:() => ({visibility:'visible',display:'block'}), performance:{now:() => now},
  })
  const request = {scenario:'mail', wantedIds:['metric'], requireReady:true, requireMenuClosed:true, afterInputSequence:4}
  assert.equal(evaluate(request), false)
  assert.equal(input.selectionMs, undefined)

  input.sequence = 5
  assert.equal(evaluate(request), false)
  assert.equal(input.selectionMs, 120)
  now = 145
  attributes['data-webui-render-state'] = 'ready'
  assert.equal(evaluate(request), false)
  assert.equal(input.rendererReadyMs, 145)
  assert.equal(input.skillDataReadyMs, undefined)

  now = 180
  attributes['data-webui-data-state'] = 'ready'
  assert.equal(evaluate(request), false)
  assert.equal(input.firstCurrentDataReadyMs, 180)
  menuOpen = false
  now = 250
  const ready = evaluate(request)
  assert.equal(ready.state, 'current_data_ready')
  assert.equal(ready.switchInput.skillDataReadyMs, 180)
  assert.equal(ready.switchInput.observationMs, 250)
})
