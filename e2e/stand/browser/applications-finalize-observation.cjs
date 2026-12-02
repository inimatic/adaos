// Exercise Applications' authored state machine with the Client expression runtime.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const root = path.resolve(__dirname, '../../..')
const client = process.argv[3] ? path.resolve(process.argv[3]) : path.join(root, 'src/adaos/integrations/adaos-client')
const esbuild = require(path.join(client, 'node_modules/esbuild'))
function loadRuntime(name) {
  const entry = path.join(client, 'src/app/runtime', name + '.ts')
  const compiled = esbuild.buildSync({ entryPoints: [entry], bundle: true, write: false, platform: 'node', format: 'cjs' })
  const mod = { exports: {} }
  new Function('module', 'exports', 'require', compiled.outputFiles[0].text)(mod, mod.exports, require)
  return mod.exports
}
const evaluate = loadRuntime('state-expression').evaluateStateExpression
const schema = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'))
const app = schema.ui.application
const page = app.desktop.pageSchema
const widgets = Object.fromEntries(page.widgets.map(w => [w.id, w]))
const receiver = 'applications.operation_activity'
const activity = page.widgets.find(w => w.dataSource?.receiver === receiver)
if (activity) {
  assert.equal(activity.type, 'feedback.taskProgress')
  assert.equal(activity.inputs.collection, true)
  assert.equal(activity.dataSource.kind, 'stream')
  assert.deepEqual(activity.dataSource.params, { application_id: '$state.selectedApplicationId' })
  assert.equal(schema.webio.receivers[receiver].snapshotPolicy, 'on_subscribe')
  assert.equal(schema.webio.receivers[receiver].mode, 'replace')
  assert.ok(evaluate(activity.visibleIf, { selectedApplicationId: 'applications' }))
  assert.ok(!evaluate(activity.visibleIf, { selectedApplicationId: '' }))
  assert.equal(activity.actions?.length || 0, 0)

  const start = app.modals['finalize-application'].schema.widgets.flatMap(w => w.actions || [])
  const submit = start.find(action => action.target === 'applications.lifecycle.finalize')
  assert.ok(submit?.followups.some(action => action.type === 'closeModal'), 'A queued transition closes the start dialog')
  assert.deepEqual(start.filter(action => action.on === 'click:close').map(action => action.type), ['closeModal'])

  // Exercise the same validation functions as the collection renderer.
  const { validTaskProgress, validTaskNextAction } = loadRuntime('task-progress')
  const snapshot = { items: [
    { task: { id: 'accept.1', status: 'input_required' }, next_action: { type: 'open_dev_ticket', ticket_id: 'dticket.example' } },
    { task: { id: 'publish.2', status: 'running', revision: 3 } },
  ] }
  const observeRows = data => data.items.map(row => ({ task: validTaskProgress(row.task), nextAction: validTaskNextAction(row.next_action) }))
  const entries = observeRows(snapshot)
  assert.deepEqual(entries.map(row => [row.task?.id, row.task?.status]), [['accept.1', 'input_required'], ['publish.2', 'running']])
  assert.equal(entries[0].nextAction?.ticket_id, 'dticket.example')
  assert.deepEqual(observeRows(structuredClone(snapshot)), entries)
  snapshot.items[1].task = { id: 'publish.2', status: 'completed', revision: 4 }
  assert.deepEqual(observeRows(snapshot).map(row => row.task.status), ['input_required', 'completed'])
  console.log(JSON.stringify({ passed: true, receiver, processes: 2, restored: true }))
  return
}
const observe = page.autoActions.find(a => a.id === 'finalize-operation-observation')
const accept = observe.action.followups[0]
assert.equal(observe.action.type, 'callMcp')
assert.equal(observe.action.dryRun, true)
assert.equal(observe.action.target, 'applications.get_operation')
assert.equal(observe.action.params.operation_id, '$state.finalizeOperation.operation.operation_id')
const operation = { operation_id: 'accept-1', application_id: 'retouch', status: 'failed',
  plan: { action: 'promote_stable', candidate_id: 'candidate-1', release_digest: 'release-1' },
  task: { id: 'accept-1', status: 'failed', error: 'Dependency conflict before data adoption.' } }
const initial = { selectedApplicationId: 'retouch', detailApplicationId: 'retouch', dashboardSection: 'dashboard',
  finalizeSubmitted: true, finalizeContext: { application_id: 'retouch', candidate_id: 'candidate-1', release_digest: 'release-1' },
  finalizeOperation: { operation: { operation_id: 'accept-1' } }, finalizeError: {}, finalizeObserved: {},
  dashboardRuntimeReleaseDigest: 'release-1', dashboardOperationTask: {}, dashboardOperationId: '',
  dashboardLatestOperation: { action: 'renew_beta', status: 'succeeded' } }
assert.equal(evaluate(widgets['finalize-submission-progress'].visibleIf, initial), true)
assert.equal(evaluate(observe.enabledIf, initial), true)
const observed = { ...initial, finalizeObserved: { operation }, finalizeObservation: { operation } }
assert.equal(evaluate(accept.enabledIf, observed), true)
assert.equal(evaluate(widgets['finalize-submission-progress'].visibleIf, observed), false)
assert.equal(evaluate(widgets['finalize-observed-progress'].visibleIf, observed), true)
assert.equal(evaluate(observe.enabledIf, observed), false)
const renewal = widgets['dashboard-positions'].inputs.buttons.find(b => b.id === 'renew_beta')
assert.equal(evaluate(renewal.enabledIf, initial), false)
assert.equal(evaluate(renewal.enabledIf, observed), true)
const blocked = { ...observed, finalizeObserved: { operation: { ...operation, status: 'unknown' } } }
assert.equal(evaluate(observe.enabledIf, blocked), false)
assert.equal(evaluate(renewal.enabledIf, blocked), true)
const expiry = widgets['dashboard-positions'].inputs.meta.find(m => m.key === 'expires_at')
assert.equal(expiry.kind, 'date')
const modal = app.modals['finalize-application'].schema.widgets.find(w => w.id === 'finalize-progress')
assert.equal(evaluate(modal.visibleIf, observed), true)
assert.equal(modal.dataSource.value, '$state.finalizeObserved.operation.task')
for (const stale of [
  { ...operation, operation_id: 'another-attempt' },
  { ...operation, application_id: 'another-app' },
  { ...operation, plan: { ...operation.plan, candidate_id: 'another-candidate' } },
  { ...operation, plan: { ...operation.plan, release_digest: 'another-release' } },
]) assert.equal(evaluate(accept.enabledIf, { ...initial, finalizeObservation: { operation: stale } }), false)
const completed = { ...observed, finalizeObserved: { operation: { ...operation, status: 'succeeded', task: { id: 'accept-1', status: 'completed' } } } }
assert.equal(evaluate(widgets['finalize-submission-progress'].visibleIf, completed), false)
assert.equal(evaluate(widgets['finalize-observed-progress'].visibleIf, completed), false)
assert.equal(evaluate(observe.enabledIf, completed), false)
assert.equal(evaluate(widgets['finalize-observed-progress'].visibleIf, { ...observed, selectedApplicationId: 'another-app' }), false)
const newerEdition={...observed,dashboardRuntimeReleaseDigest:'newer-release'}
assert.equal(evaluate(widgets['finalize-observed-progress'].visibleIf,newerEdition),false)
assert.equal(evaluate(widgets['finalize-submission-progress'].visibleIf,newerEdition),false)
assert.equal(evaluate(observe.enabledIf,newerEdition),false)
console.log(JSON.stringify({ passed: true, latestOperation: 'renew_beta', retainedFinalize: 'failed' }))
