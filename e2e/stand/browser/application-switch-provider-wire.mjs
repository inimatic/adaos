import { performance } from 'node:perf_hooks'
import { setTimeout as sleep } from 'node:timers/promises'

const knownErrors = new Set([
  'context_missing', 'context_stale', 'not_authorized', 'authority_invalid',
  'binding_unavailable', 'binding_mismatch', 'application_context_invalid',
  'application_access_denied', 'browser_control_busy', 'tool_permission_denied', 'deadline_exceeded',
])
const knownReasons = new Set([
  'materialization_rebuilding', 'materialization_changed', 'materialization_unpublished',
  'materialization_origin_unqualified', 'materialized_application_missing', 'navigation_pending',
  'materialization_subject_mismatch', 'selection_missing', 'selection_release_changed',
  'launch_scope_mismatch', 'application_claim_mismatch', 'release_claim_mismatch',
  'runtime_activation_pending', 'runtime_activation_failed',
  'deadline_before_dispatch', 'deadline_before_handler', 'invocation_deadline_exceeded',
])
const timingFields = new Set([
  'runtime-selection', 'application-admission', 'application-decision', 'application-projection',
  'selection-worker-queue', 'selection-desktop-principal', 'selection-launch', 'selection-component',
  'selection-runtime', 'selection-trial-queue', 'selection-trial-resolution', 'selection-trial-manager',
  'selection-prepare-binding',
  'application-decision-queue', 'application-decision-work', 'action-admission',
  'executor-binding', 'skill-dispatch', 'control-queue', 'principal', 'authority', 'publication-wait', 'total',
  'invocation-setup', 'dispatch-queue', 'local-execution', 'result-settlement',
  'worker-runtime', 'worker-release-authority', 'worker-slot-verification', 'worker-access-verification',
  'worker-access-desktop', 'worker-access-grant-set',
  'worker-acceptance', 'worker-provider-call', 'worker-result-resolution',
  'launch-surface', 'launch-surface-recheck', 'native-channel', 'launcher-package',
  'release-source', 'release-interface', 'runtime-admission',
  'principal-store', 'principal-facts', 'principal-desktop', 'principal-subject',
  'ingress', 'authentication-queue', 'authentication', 'attachment-queue', 'attachment',
])
const ms = value => Math.round(value * 1000) / 1000

// Keep only observations belonging to the configured task room and target
// scenarios. No argument, tool name, credential, launch value, result body,
// unknown error detail, or unconfirmed generation is written to the receipt.
export function observeSwitchProviderWire(page, { origins, room, cases, maxRows = 1024 }) {
  const allowedOrigins = new Set(origins)
  const contextPath = '/api/node/yjs/webspaces/' + encodeURIComponent(room) + '/invocation-context'
  const targets = new Map(cases.map(item => [item.scenario_id, item]))
  const requests = new WeakMap()
  const records = []
  const pending = new Set()
  let overflow = 0

  function onRequest(request) {
    if (request.method() !== 'POST') return
    const url = new URL(request.url())
    if (!allowedOrigins.has(url.origin)) return
    const kind = url.pathname === contextPath ? 'issue' : url.pathname === '/api/tools/call' ? 'tool' : null
    if (kind === null) return
    const payload = request.postData()
    if (!payload || payload.length > 64 * 1024) return
    let body
    try { body = JSON.parse(payload) } catch { return }
    const context = kind === 'issue' ? body : body?.context
    if (!context || (kind === 'tool' && context.webspace_id !== room)) return
    const target = targets.get(context.scenario_id)
    if (!target) return
    if (records.length >= maxRows) { overflow++; return }
    const expected = typeof context.projection_generation === 'string' &&
      /^[a-zA-Z0-9._:-]{1,128}$/.test(context.projection_generation) ? context.projection_generation : null
    const row = {
      kind, target: target.scenario_id, startedMs: ms(performance.now()),
      appClaim: context.application_id == null ? 'absent' :
        context.application_id === target.application_id ? 'match' : 'different',
      releaseClaim: context.application_release_digest == null ? 'absent' :
        context.application_release_digest === target.release_digest ? 'match' : 'different',
      hasBodyLaunchReference: Boolean(body.invocation_context_ref || context.invocation_context_ref),
    }
    records.push({ row, expected })
    requests.set(request, row)
  }

  function onResponse(response) {
    const row = requests.get(response.request())
    if (!row) return
    row.status = response.status()
    row.elapsedMs = ms(performance.now() - row.startedMs)
    const headers = response.headers()
    row.hasInvocationReceipt = Boolean(headers['x-adaos-invocation-id'])
    const timing = Object.fromEntries([...String(headers['server-timing'] || '').slice(0, 2048)
      .matchAll(/(?:^|,)\s*([a-z-]+);dur=([0-9.]+)(?=\s*(?:,|$))/g)]
      .filter(([, label, value]) => timingFields.has(label) && Number.isFinite(Number(value)))
      .map(([, label, value]) => [label, Number(value)]))
    if (Object.keys(timing).length) row.serverTimingMs = timing
    const length = Number(headers['content-length'])
    if (![403, 408, 409, 422, 429, 503].includes(row.status) || !(length > 0 && length <= 4096) ||
        !/^application\/json(?:;|$)/i.test(headers['content-type'] || '')) return
    const work = response.json().then(body => {
      const detail = body?.detail
      const code = typeof detail === 'string' ? detail : detail?.code || detail?.error
      if (knownErrors.has(code)) row.code = code
      if (knownReasons.has(detail?.reason)) row.reason = detail.reason
    }).catch(() => {})
    pending.add(work)
    work.then(() => pending.delete(work))
  }
  function onFailed(request) {
    const row = requests.get(request)
    if (row && row.status === undefined) row.transportFailed = true
  }
  page.on('request', onRequest)
  page.on('response', onResponse)
  page.on('requestfailed', onFailed)

  return async samples => {
    page.off('request', onRequest)
    page.off('response', onResponse)
    page.off('requestfailed', onFailed)
    if (pending.size) await Promise.race([Promise.all(pending), sleep(250)])
    const committed = new Map(samples.filter(({ready, generation}) => ready && generation)
      .map(sample => [sample.generation, sample]))
    return {
      overflow, pendingErrorDetails: pending.size,
      requests: records.map(({row, expected}) => {
        const sample = expected ? committed.get(expected) : null
        return {...row, sampleIndex: sample?.target === row.target ? sample.index : null}
      }),
    }
  }
}
