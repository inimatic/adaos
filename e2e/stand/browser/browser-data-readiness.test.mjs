import test from 'node:test'
import assert from 'node:assert/strict'
import {missingRequiredData, switchPresentationQualification} from './browser-data-readiness.mjs'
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
