import { chromium } from '@playwright/test'
import crypto from 'node:crypto'
import fs from 'node:fs/promises'
import path from 'node:path'
import { redactDiagnosticValue } from './diagnostic-redaction.mjs'
import { isOptionalLocalDiscoveryRequest } from './controlled-faults.mjs'
import { isObservedRead, readIdentity, readPerformance, performanceBudgetsForProfile, reportPerformanceFindings } from './browser-performance.mjs'
import { missingRequiredData, presentRuntimeDataStates } from './browser-data-readiness.mjs'
import { observeFormContract } from './form-contract-probe.mjs'

if (process.env.ENV_TYPE !== 'dev') {
  throw new Error('Builder candidate browser feedback requires ENV_TYPE=dev')
}

const scenario = String(process.env.ADAOS_E2E_SCENARIO_ID || '').trim()
const webspace = String(process.env.ADAOS_E2E_WEBSPACE_ID || '').trim()
const subnet = String(process.env.ADAOS_E2E_SUBNET_ID || '').trim()
const token = String(process.env.ADAOS_E2E_HUB_TOKEN || '').trim()
const output = path.resolve(process.env.ADAOS_E2E_OUTPUT || 'e2e/artifacts/builder-browser-feedback')
const hub = String(process.env.ADAOS_E2E_HUB_URL || 'http://127.0.0.1:8777').replace(/\/$/, '')
const client = String(process.env.ADAOS_E2E_CLIENT_URL || 'http://127.0.0.1:8100/')
const sourceDigest = String(process.env.ADAOS_E2E_SOURCE_DIGEST || '').trim()
const expectedMaterialization = JSON.parse(process.env.ADAOS_E2E_EXPECTED_MATERIALIZATION || '{}')
const captureOnly = process.env.ADAOS_E2E_CAPTURE_ONLY === '1'
const formContract = JSON.parse(process.env.ADAOS_E2E_FORM_CONTRACT || 'null')
const requiredInitialDataWidgets = JSON.parse(process.env.ADAOS_E2E_REQUIRED_INITIAL_DATA_WIDGETS || '[]')
const localStackNavigation = JSON.parse(process.env.ADAOS_E2E_LOCAL_STACK_NAVIGATION || '[]')
const spaceKind = String(process.env.ADAOS_E2E_SPACE_KIND || 'development').trim()
const timeoutMs = Number(process.env.ADAOS_E2E_TIMEOUT_MS || 90_000)
const authoritativeRuntimeOrigin = new URL(hub).origin
const admittedPlatformApiOrigins = new Set(
  JSON.parse(process.env.ADAOS_E2E_PLATFORM_API_ORIGINS || '[]')
    .map(value => new URL(String(value)).origin),
)
const startupTimeoutMs = Math.min(timeoutMs, 90_000)
const interactionTimeoutMs = Math.min(timeoutMs, 10_000)
const commandSequence = String(process.env.ADAOS_E2E_COMMAND_SEQUENCE || '').split(',')
  .map(value => value.trim()).filter(Boolean).map(value => {
    const [command, option] = value.split(':', 2).map(part => part.trim())
    return { command, option: option || null }
  })
const recordEditorCommands = new Set(
  String(process.env.ADAOS_E2E_RECORD_EDITOR_COMMANDS || '').split(',')
    .map(value => value.trim()).filter(Boolean),
)

function isAdmittedPlatformControlRequest(target) {
  return admittedPlatformApiOrigins.has(target.origin)
    && /^\/v1\/browser\/hubs\/[^/]+\/lifecycle(?:\/watch)?$/.test(target.pathname)
}
let recordEditorWorkflows = new Map()
try {
  const parsed = JSON.parse(process.env.ADAOS_E2E_RECORD_EDITOR_WORKFLOWS || '[]')
  recordEditorWorkflows = new Map(
    (Array.isArray(parsed) ? parsed : [])
      .filter(item => item && typeof item === 'object' && typeof item.open_command === 'string')
      .map(item => [item.open_command, item]),
  )
} catch {}

if (!scenario || !webspace || !subnet || !token) {
  throw new Error('Scenario, paired DEV webspace, subnet, and local control token are required')
}

await fs.mkdir(output, { recursive: true })
const url = new URL(client)
for (const [key, value] of Object.entries({
  intent: 'webspace.open',
  zone: 'lo',
  subnet_id: subnet,
  webspace_id: webspace,
  space_kind: spaceKind,
  expected_scenario_id: scenario,
  adaos_hub_base: hub,
  try_local_hub: '1',
  runtime_debug: '1',
})) url.searchParams.set(key, value)

const automationSource = /^automation_sha256_([a-f0-9]{64})$/.exec(expectedMaterialization.source_fingerprint || '')
if (spaceKind === 'development' && automationSource && expectedMaterialization.revision) {
  url.searchParams.set('preview_stage', 'automation')
  url.searchParams.set('expected_revision', expectedMaterialization.revision)
  url.searchParams.set('expected_ui_digest', `sha256:${automationSource[1]}`)
}

const report = {
  schema: 'adaos.builder.browser_feedback.v1',
  scenario_id: scenario,
  webspace_id: webspace,
  space_kind: spaceKind,
  source_digest: sourceDigest || null,
  runtime_url: hub,
  client_url: client,
  samples: [],
  passed: false,
}
const browser = await chromium.launch({
  headless: true,
  ...(process.env.ADAOS_BUILDER_BROWSER_CHANNEL ? {channel: process.env.ADAOS_BUILDER_BROWSER_CHANNEL} : {}),
})

const blockingTextPatterns = [
  /renderer failed to load/i,
  /scenario not found/i,
  /installed skill runtime is out of sync/i,
  /showing the last successful data while the source reconnects/i,
]

const pendingDataStates = new Set(['idle', 'loading'])
const nonAuthoritativeDataStates = new Set(['stale', 'unavailable', 'error'])
// A stream is authoritative runtime data too. Treating it as static allowed the
// gate to accept `ready` before its first value, close the browser, and cancel
// the very snapshot request it was supposed to qualify.
const runtimeDataKinds = new Set(['skill', 'api', 'mcp', 'resourceQuery', 'stream'])

const sensitiveDiagnosticKey = /(authorization|cookie|credential|password|secret|token|value|body|content|message|subject|recipient|email|raw|payload|data|query)/i

function boundedDiagnosticFields(value, depth = 0) {
  if (!value || typeof value !== 'object' || depth > 1) return undefined
  const result = {}
  for (const [key, raw] of Object.entries(value).slice(0, 16)) {
    if (sensitiveDiagnosticKey.test(key)) {
      result[key] = '[redacted]'
    } else if (['string', 'boolean', 'number'].includes(typeof raw)) {
      result[key] = typeof raw === 'string' ? raw.slice(0, 512) : raw
    } else if (Array.isArray(raw)) {
      result[key] = raw.slice(0, 8)
        .filter(item => ['string', 'boolean', 'number'].includes(typeof item))
        .map(item => typeof item === 'string' ? item.slice(0, 256) : item)
    } else if (raw && typeof raw === 'object') {
      result[key] = boundedDiagnosticFields(raw, depth + 1)
    }
  }
  return result
}

function boundedToolFailureDiagnostic(request, response, bodyText) {
  let tool = null
  let argumentsProjection
  let contextProjection
  try {
    const payload = JSON.parse(request.postData() || '{}')
    const target = payload?.target ?? payload?.tool
    tool = typeof target === 'string' ? target.slice(0, 256) : null
    argumentsProjection = boundedDiagnosticFields(payload?.params ?? payload?.arguments)
    contextProjection = boundedDiagnosticFields(payload?.context)
  } catch {}
  let body = null
  try {
    body = JSON.parse(bodyText)
  } catch {
    body = bodyText
  }
  const detail = body && typeof body === 'object' && 'detail' in body ? body.detail : body
  const diagnostic = { tool }
  if (argumentsProjection && Object.keys(argumentsProjection).length) {
    diagnostic.arguments = argumentsProjection
  }
  if (contextProjection && Object.keys(contextProjection).length) {
    diagnostic.context = contextProjection
  }
  if (typeof detail === 'string') {
    diagnostic.detail = detail.slice(0, 2048)
  } else if (detail && typeof detail === 'object') {
    const layers = [
      detail,
      detail.toolResult,
      detail.toolResult?.detail,
      detail.technical_detail,
    ].filter(layer => layer && typeof layer === 'object')
    for (const layer of layers) {
      for (const key of ['ok', 'status', 'error', 'reason', 'message', 'permission_id', 'application_id', 'retryable']) {
        if (diagnostic[key] === undefined && ['string', 'boolean', 'number'].includes(typeof layer[key])) {
          diagnostic[key] = typeof layer[key] === 'string'
            ? layer[key].slice(0, 2048)
            : layer[key]
        }
      }
    }
    if (typeof detail.detail === 'string') diagnostic.detail = detail.detail.slice(0, 2048)
    if (typeof detail.technical_detail?.tool === 'string') {
      diagnostic.technical_tool = detail.technical_detail.tool.slice(0, 256)
    }
  }
  const headers = response.headers()
  const trace = String(headers['x-adaos-trace'] || headers['x-request-id'] || '').trim()
  if (trace) diagnostic.trace_id = trace.slice(0, 256)
  return diagnostic
}

function formatToolFailureDiagnostic(diagnostic) {
  if (!diagnostic || typeof diagnostic !== 'object') return ''
  const parts = []
  for (const key of ['tool', 'error', 'reason', 'message', 'detail', 'trace_id']) {
    if (diagnostic[key] !== null && diagnostic[key] !== undefined && diagnostic[key] !== '') {
      parts.push(`${key}=${String(diagnostic[key])}`)
    }
  }
  if (diagnostic.arguments) parts.push(`arguments=${JSON.stringify(diagnostic.arguments)}`)
  if (diagnostic.context) parts.push(`context=${JSON.stringify(diagnostic.context)}`)
  return parts.length ? ` [${parts.join(' ')}]` : ''
}

async function waitForAuthoritativeData(page, sample, checkpoint) {
  // A workspace route can enqueue multiple independent reads on a cold DEV
  // runtime. Observe their eventual results separately from the read-latency
  // budgets. Initial-viewport and tab checks retain their existing bounds.
  const settleTimeoutMs = Math.min(timeoutMs, checkpoint.startsWith('workspace:') ? 60_000 : 30_000)
  try {
    await page.waitForFunction(({ pending, runtime, present, required }) => {
      const visible = element => {
        const style = getComputedStyle(element)
        return element.getClientRects().length > 0
          && style.visibility !== 'hidden'
          && style.display !== 'none'
      }
      const widgets = [...document.querySelectorAll('[data-webui-data-state]')].filter(visible)
      return required.every(id => widgets.some(element => element.getAttribute('data-webui-widget-id') === id
        && runtime.includes(element.getAttribute('data-webui-data-kind'))
        && present.includes(element.getAttribute('data-webui-data-state'))
        && element.getAttribute('data-webui-data-has-value') === 'true')) && widgets.every(element => {
        const state = String(element.getAttribute('data-webui-data-state') || 'idle')
        const kind = String(element.getAttribute('data-webui-data-kind') || '')
        const hasValue = element.getAttribute('data-webui-data-has-value') === 'true'
        const expectsValue = state === 'refreshing' || (runtime.includes(kind) && present.includes(state))
        return !pending.includes(state) && (!expectsValue || hasValue)
      })
    }, { pending: [...pendingDataStates], runtime: [...runtimeDataKinds],
      present: presentRuntimeDataStates,
      required: checkpoint === 'initial' ? requiredInitialDataWidgets : [] }, { timeout: settleTimeoutMs })
  } catch {
    // Record the concrete widget states below instead of losing the useful evidence
    // behind a generic Playwright timeout.
  }

  const states = await page.evaluate(() => {
    const visible = element => {
      const style = getComputedStyle(element)
      return element.getClientRects().length > 0
        && style.visibility !== 'hidden'
        && style.display !== 'none'
    }
    return [...document.querySelectorAll('[data-webui-data-state]')]
      .filter(visible)
      .map(element => ({
        id: element.getAttribute('data-webui-widget-id') || 'unknown',
        kind: element.getAttribute('data-webui-data-kind') || 'unknown',
        state: element.getAttribute('data-webui-data-state') || 'idle',
        has_value: element.getAttribute('data-webui-data-has-value'),
      }))
  })
  const pending = states.filter(item => pendingDataStates.has(item.state)
    || ((item.state === 'refreshing' || (runtimeDataKinds.has(item.kind) && presentRuntimeDataStates.includes(item.state)))
      && item.has_value !== 'true'))
  const nonAuthoritative = states.filter(item => nonAuthoritativeDataStates.has(item.state))
  if (checkpoint === 'initial') {
    for (const id of missingRequiredData(requiredInitialDataWidgets, states, [...runtimeDataKinds])) {
      sample.hard_failures.push('Required initial runtime data was not observed: ' + id)
    }
  }
  sample.checks.push({
    kind: 'authoritative-data-settlement',
    checkpoint,
    widgets: states.length,
    states,
  })
  // Hash actual runtime values and controller state, not just loading flags.
  // A later behavioral proof must remain bound to this concrete state.
  const snapshot = await page.evaluate(async () => {
    const host = [...document.querySelectorAll('[data-webui-widget-id]')]
      .map(element => window.ng?.getComponent(element)).find(component => component?.pageData && component?.pageState)
    if (!host || !(host.pageData.runtimeDataSourceLastValue instanceof Map)) return null
    const hash = async value => {
      const bytes = new TextEncoder().encode(JSON.stringify(value))
      return 'sha256:' + [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))]
        .map(byte => byte.toString(16).padStart(2, '0')).join('')
    }
    try {
      return {controller_digest: await hash(host.pageState.getSnapshot()),
        data_sources: await Promise.all([...host.pageData.runtimeDataSourceLastValue.entries()]
          .map(async ([key, row]) => ({identity_digest: await hash(key), value_digest: await hash(row.value)})))}
    } catch { return null }
  })
  sample.state_snapshots ||= []
  sample.state_snapshots.push({checkpoint, snapshot})
  if (pending.length) {
    sample.hard_failures.push(
      `Data did not settle at ${checkpoint}: ${pending.map(item => `${item.id}=${item.state}`).join(', ')}`,
    )
  }
  if (nonAuthoritative.length) {
    sample.hard_failures.push(
      `Data is not authoritative at ${checkpoint}: ${nonAuthoritative.map(item => `${item.id}=${item.state}`).join(', ')}`,
    )
  }
  return pending.length === 0 && nonAuthoritative.length === 0
}

function commandLocator(page, commandId, marker = null) {
  const selector = `[data-command-id="${commandId}"]`
  if (!marker) return page.locator(selector).filter({ visible: true }).first()
  return page.locator([
    'tr',
    'ion-item.collection-focus-item',
    'button.note-card-main',
    '.tree-widget__node',
  ].join(', ')).filter({ hasText: marker }).locator(selector).filter({ visible: true }).first()
}

async function dismissSystemOverlays(page, sample, { waitMs = 0 } = {}) {
  const componentUpdates = page.locator('.component-updates-panel').filter({ visible: true }).first()
  if (waitMs > 0) {
    try {
      await componentUpdates.waitFor({ state: 'visible', timeout: waitMs })
    } catch {}
  }
  if (!(await componentUpdates.count())) return
  const close = componentUpdates.locator('.component-updates-panel__tools button').last()
  await close.click({ timeout: interactionTimeoutMs })
  await componentUpdates.waitFor({ state: 'hidden', timeout: interactionTimeoutMs })
  sample.checks.push({
    kind: 'system-overlay-dismissed',
    overlay: 'component-updates',
  })
}

function fallbackFieldValue(fieldId, inputType, marker) {
  const id = String(fieldId || '').toLowerCase()
  if (inputType === 'email') return `${marker}@example.invalid`
  if (inputType === 'url') return 'https://example.invalid'
  if (inputType === 'tel' || /phone/.test(id)) return '+10000000000'
  if (/endpoint|address|ip/.test(id)) return '127.0.0.1'
  if (/user|owner/.test(id)) return 'builder'
  if (/secret.*ref|credential.*ref/.test(id)) return `secret/ssh/${marker}`
  return marker
}

async function fillDisposableCreateForm(modal, marker) {
  const fields = modal.locator('[data-webui-field-id]').filter({ visible: true })
  const fieldCount = await fields.count()
  let markerApplied = false
  let populated = 0
  for (let index = 0; index < fieldCount; index += 1) {
    const field = fields.nth(index)
    const fieldId = String(await field.getAttribute('data-webui-field-id') || '')
    const fieldType = String(await field.getAttribute('data-webui-field-type') || '')
    if (fieldType === 'singleChoice') {
      const choice = field.locator('input[type="radio"]:not([disabled])').first()
      if (await choice.count()) {
        await choice.check()
        populated += 1
      }
      continue
    }
    if (fieldType === 'multiChoice') {
      const choice = field.locator('input[type="checkbox"]:not([disabled])').first()
      if (await choice.count()) {
        await choice.check()
        populated += 1
      }
      continue
    }
    if (fieldType === 'toggle') {
      const toggle = field.locator('input[type="checkbox"]:not([disabled])').first()
      if (await toggle.count()) {
        await toggle.check()
        populated += 1
      }
      continue
    }
    const select = field.locator('select:not([disabled])').first()
    if (await select.count()) {
      const values = await select.locator('option').evaluateAll(options => options
        .map(option => option.value)
        .filter(value => String(value || '').trim()))
      if (values.length) {
        await select.selectOption(values[0])
        populated += 1
      }
      continue
    }
    const control = field.locator('input:not([type="radio"]):not([type="checkbox"]):not([disabled]), textarea:not([disabled])').first()
    if (!(await control.count())) continue
    const inputType = String(await control.getAttribute('type') || 'text').toLowerCase()
    const placeholder = String(await control.getAttribute('placeholder') || '').trim()
    let value
    if (inputType === 'number') {
      value = /^-?\d+(?:\.\d+)?$/.test(placeholder) ? placeholder : '1'
    } else if (['date', 'datetime-local'].includes(inputType)) {
      value = inputType === 'date' ? '2030-01-01' : '2030-01-01T12:00'
    } else if (inputType === 'time') {
      value = '12:00'
    } else if (!markerApplied && /(^|[._-])(name|title|hostname|label)($|[._-])/i.test(fieldId)) {
      value = marker
      markerApplied = true
    } else {
      value = placeholder || fallbackFieldValue(fieldId, inputType, marker)
    }
    await control.fill(String(value))
    populated += 1
  }
  if (!markerApplied) {
    throw new Error('Disposable browser record has no identifiable name/title field')
  }
  if (!populated) throw new Error('Disposable browser create form has no fillable controls')
  return { field_count: fieldCount, populated }
}

async function ensureRecordEditorRow(page, sample, workflow, layout) {
  const existing = commandLocator(page, workflow.open_command)
  if (await existing.count()) return null
  if (!workflow.create_command || !workflow.delete_command) {
    throw new Error(
      `Record editor ${workflow.open_command} has no safe create/delete browser setup`,
    )
  }
  const create = commandLocator(page, workflow.create_command)
  await create.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
  await create.click({ timeout: interactionTimeoutMs })
  const modal = page.locator('ion-modal.show-modal').last()
  await modal.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
  const marker = `builder-e2e-${layout}-${Date.now().toString(36)}`
  const filled = await fillDisposableCreateForm(modal, marker)
  const submit = modal.locator(`[data-command-id="${workflow.create_command}"]`).filter({ visible: true }).first()
  await submit.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
  await submit.click({ timeout: interactionTimeoutMs })
  await modal.waitFor({ state: 'hidden', timeout: interactionTimeoutMs })
  const createdRowAction = commandLocator(page, workflow.open_command, marker)
  await createdRowAction.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
  sample.checks.push({
    kind: 'disposable-record-create',
    open_command: workflow.open_command,
    create_command: workflow.create_command,
    marker,
    ...filled,
  })
  return { workflow, marker }
}

async function cleanupDisposableRecord(page, sample, created) {
  const { workflow, marker } = created
  const strayModal = page.locator('ion-modal.show-modal').last()
  if (await strayModal.count()) {
    const close = strayModal.locator('ada-schema-modal ion-header ion-button').last()
    if (await close.count()) await close.click({ timeout: interactionTimeoutMs })
    else await page.keyboard.press('Escape')
    await strayModal.waitFor({ state: 'hidden', timeout: interactionTimeoutMs })
  }
  const open = commandLocator(page, workflow.open_command, marker)
  await open.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
  await open.click({ timeout: interactionTimeoutMs })
  const modal = page.locator('ion-modal.show-modal').last()
  await modal.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
  const deleteButton = modal.locator(`[data-command-id="${workflow.delete_command}"]`).filter({ visible: true }).first()
  await deleteButton.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
  await deleteButton.click({ timeout: interactionTimeoutMs })
  const alert = page.locator('ion-alert').filter({ visible: true }).last()
  try {
    await alert.waitFor({ state: 'visible', timeout: Math.min(interactionTimeoutMs, 3_000) })
    const confirm = alert.locator('button.alert-button').last()
    await confirm.click({ timeout: interactionTimeoutMs })
  } catch {
    // Confirmation is optional; a successful direct delete still closes the editor.
  }
  await modal.waitFor({ state: 'hidden', timeout: interactionTimeoutMs })
  await commandLocator(page, workflow.open_command, marker).waitFor({
    state: 'hidden',
    timeout: interactionTimeoutMs,
  })
  sample.checks.push({
    kind: 'disposable-record-cleanup',
    open_command: workflow.open_command,
    delete_command: workflow.delete_command,
    marker,
  })
}

try {
  const layouts = {
    wide: { width: 1440, height: 1000 },
    compact: { width: 390, height: 844 },
  }
  for (const [layout, viewport] of Object.entries(layouts)) {
    console.error(`[builder-browser-feedback] ${layout}:context:start`)
    const context = await browser.newContext({ viewport, ...(formContract?.checks.length ? { serviceWorkers: 'block' } : {}) })
    if (captureOnly) {
      await context.route('**/api/tools/call', route => {
        const request = route.request()
        if (request.method() !== 'POST') return route.continue()
        let body
        try { body = request.postDataJSON() } catch {}
        return body?.intent === 'read' ? route.continue() : route.abort('blockedbyclient')
      })
    }
    await context.addInitScript(({ hub, token, subnet, webspace }) => {
      window.__ADAOS_DEBUG__ = true
      window.__ADAOS_BASE__ = hub
      window.__ADAOS_FIXED_RUNTIME_BASE__ = hub
      window.__ADAOS_TOKEN__ = token
      for (const [key, value] of Object.entries({
        adaos_device_id: 'builder-browser-feedback',
        adaos_webspace_id: webspace,
        adaos_hub_base: hub,
        adaos_local_hub_base: hub,
        adaos_try_local_hub: '1',
        adaos_hub_token: token,
        adaos_local_subnet_id: subnet,
        adaos_selected_zone: 'lo',
        adaos_last_used_zone: 'lo',
        adaos_env_type: 'dev',
      })) localStorage.setItem(key, value)
    }, { hub, token, subnet, webspace })

    const page = await context.newPage()
    await context.tracing.start({screenshots: true, snapshots: true, sources: true})
    page.setDefaultTimeout(interactionTimeoutMs)
    page.setDefaultNavigationTimeout(startupTimeoutMs)
    const sample = {
      layout,
      viewport,
      checks: [],
      page_errors: [],
      console_errors: [],
      request_failures: [],
      foreign_api_origins: [],
      platform_control_requests: [],
      tool_calls: [],
      client_assets: [],
      hard_failures: [],
      warnings: [],
      environment: {browser_version: browser.version(), runner: 'builder-candidate-feedback'},
    }
    const observedReads = [], readStarts = new Map(), paintTimings = {}
    page.on('request', request => {
      const target = new URL(request.url())
      if (!target.pathname.startsWith('/api/')) return
      let body
      try { body = request.postDataJSON() } catch {}
      const method = request.method()
      const contract = { dry_run: body?.dry_run, intent: body?.intent }
      const identity = readIdentity(request.url(), method, body)
      const row = {identity, path:target.pathname, tool:body?.tool_id || body?.tool || null,
        readOnly:isObservedRead(method, target.pathname, contract),
        startedAt:Date.now()}
      observedReads.push(row); readStarts.set(request, { row, contract })
    })
    page.on('requestfinished', request => {
      const row = readStarts.get(request)?.row
      if (row) { row.duration_ms=Date.now()-row.startedAt; delete row.startedAt }
    })
    report.samples.push(sample)
    // Collect the Hub identity alongside browser startup. A failed probe belongs to this
    // viewport's report; it must not discard the preceding viewport's evidence.
    const identityProbe = context.request.get(`${hub}/api/status`, {
      headers: {'X-AdaOS-Token': token}, timeout: startupTimeoutMs,
    }).then(async response => {
      if (!response.ok()) throw new Error(`HTTP ${response.status()}`)
      const status = await response.json()
      sample.runtime_identity = {core: status.adaos, runtime: status.runtime}
    }).catch(error => {
      sample.runtime_identity_failure = {path: '/api/status', error: error.name}
      sample.hard_failures.push('The Hub identity could not be observed for this viewport')
    })
    const responseDiagnosticTasks = [identityProbe]
    const toolRequestStartedAt = new WeakMap()
    page.on('request', request => {
      try {
        const target = new URL(request.url())
        if ((target.pathname.startsWith('/api/') || target.pathname.startsWith('/v1/'))
          && target.origin !== authoritativeRuntimeOrigin
          && !isAdmittedPlatformControlRequest(target)
          && !isOptionalLocalDiscoveryRequest({url: request.url(), method: request.method()})
          && !sample.foreign_api_origins.includes(target.origin)) {
          sample.foreign_api_origins.push(target.origin)
        }
        if (target.origin !== authoritativeRuntimeOrigin && isAdmittedPlatformControlRequest(target)) {
          const controlRequest = `${request.method()} ${target.origin}${target.pathname}`
          if (!sample.platform_control_requests.includes(controlRequest)) {
            sample.platform_control_requests.push(controlRequest)
          }
        }
        if (target.pathname === '/api/tools/call') {
          toolRequestStartedAt.set(request, Date.now())
        }
      } catch {}
    })
    page.on('pageerror', error => sample.page_errors.push(String(error.message || error)))
    page.on('console', message => {
      if (message.type() !== 'error') return
      sample.console_errors.push(message.text())
      responseDiagnosticTasks.push(Promise.all(message.args().map(async argument => {
        try {
          return await argument.evaluate(value => {
            if (!value || typeof value !== 'object' || typeof value.name !== 'string' || typeof value.message !== 'string') {
              return null
            }
            return {
              name: value.name.slice(0, 120),
              message: value.message.slice(0, 4000),
              stack: typeof value.stack === 'string' ? value.stack.slice(0, 8000) : '',
            }
          })
        } catch { return null }
      })).then(details => {
        const errors = details.filter(Boolean)
        if (errors.length) (sample.console_error_details ??= []).push({text: message.text(), errors})
      }))
    })
    page.on('response', response => {
      const request = response.request()
      const observation = readStarts.get(request)
      if (observation) {
        // An explicit read is admitted by Core against the selected tool manifest.
        observation.row.readOnly = isObservedRead(
          request.method(), observation.row.path, observation.contract, response.status(),
        )
      }
      let target
      try {
        target = new URL(response.url())
      } catch {
        return
      }
      if (target.origin === new URL(client).origin && /\.(m?js|css)$/.test(target.pathname) && response.ok()) {
        responseDiagnosticTasks.push(response.body().then(bytes => {
          sample.client_assets.push({path: target.pathname, size_bytes: bytes.length,
            digest: 'sha256:' + crypto.createHash('sha256').update(bytes).digest('hex')})
        }).catch(error => sample.client_assets.push({path: target.pathname, error: String(error.message || error)})))
      }
      if (target.pathname === '/api/tools/call') {
        const startedAt = toolRequestStartedAt.get(request)
        responseDiagnosticTasks.push(
          response.text()
            .then(bodyText => {
              const diagnostic = boundedToolFailureDiagnostic(request, response, bodyText)
              sample.tool_calls.push({
                ...diagnostic,
                http_status: response.status(),
                duration_ms: startedAt ? Date.now() - startedAt : null,
                started_at: startedAt ? new Date(startedAt).toISOString() : null,
                correlation_ids: (() => {
                  const found = []
                  const walk = (value, depth = 0) => {
                    if (!value || typeof value !== 'object' || depth > 8 || found.length >= 48) return
                    for (const [key, child] of Object.entries(value)) {
                      if (/^(root_job_id|job_id|run_id|task_id|request_id|receipt_ref|source_message_id)$/.test(key)
                        && typeof child === 'string') found.push({kind: key, value: child.slice(0, 500)})
                      else if (child && typeof child === 'object') walk(child, depth + 1)
                    }
                  }
                  try { walk(JSON.parse(bodyText)) } catch {}
                  return found
                })(),
              })
            })
            .catch(() => {}),
        )
      }
      if (response.status() < 400 || !['document', 'fetch', 'xhr'].includes(request.resourceType())) return
      const failure = {
        method: request.method(),
        status: response.status(),
        url: response.url(),
      }
      sample.request_failures.push(failure)
      if (target.pathname === '/api/tools/call') {
        responseDiagnosticTasks.push(
          response.text()
            .then(bodyText => {
              failure.diagnostic = boundedToolFailureDiagnostic(request, response, bodyText)
            })
            .catch(() => {}),
        )
      }
    })
    page.on('requestfailed', request => {
      sample.request_failures.push({
        method: request.method(),
        status: 0,
        url: request.url(),
        error: request.failure()?.errorText || 'request_failed',
      })
    })

    try {
      console.error(`[builder-browser-feedback] ${layout}:navigation:start`)
      const navigationStartedAt = Date.now()
      await page.goto(url.href, { waitUntil: 'domcontentloaded' })
      paintTimings.document_ms = Date.now()-navigationStartedAt
      await dismissSystemOverlays(page, sample, { waitMs: Math.min(interactionTimeoutMs, 5_000) })
      const readMaterialization = () => page.evaluate(() => {
        const value = window.__ADAOS_DEBUG_STATE__?.()?.sync?.materialization || {}
        return { revision: value.materializationRevision, source_fingerprint: value.sourceFingerprint,
          application_id: value.applicationId, release_digest: value.applicationReleaseDigest }
      })
      try {
        await page.waitForFunction(({ scenario, expected }) => {
          const sync = window.__ADAOS_DEBUG_STATE__?.()?.sync
          const value = sync?.materialization
          if (!sync?.materializationReady || value?.currentScenario !== scenario) return false
          const identity = { revision: value.materializationRevision, source_fingerprint: value.sourceFingerprint,
            application_id: value.applicationId, release_digest: value.applicationReleaseDigest }
          return Object.entries(expected).every(([key, required]) => identity[key] === required)
        }, { scenario, expected: expectedMaterialization }, { timeout: startupTimeoutMs })
      } finally {
        sample.observed_materialization = await readMaterialization().catch(() => undefined)
      }
      paintTimings.materialization_ms = Date.now()-navigationStartedAt
      for (const [key, value] of Object.entries(expectedMaterialization)) {
        if (sample.observed_materialization[key] !== value) {
          throw new Error(`Candidate materialization identity mismatch: ${key}`)
        }
      }
      await page.waitForFunction(() => {
        return [...document.querySelectorAll('[data-webui-widget-id]')]
          .some(element => element.getClientRects().length > 0)
      }, undefined, { timeout: startupTimeoutMs })
      await dismissSystemOverlays(page, sample)
      console.error(`[builder-browser-feedback] ${layout}:authoritative:initial`)
      const initialDataStartedAt = Date.now()
      let authoritativeDataSettled = await waitForAuthoritativeData(page, sample, 'initial')
      paintTimings.initial_data_wait_ms = Date.now()-initialDataStartedAt
      paintTimings.first_useful_data_ms = Date.now()-navigationStartedAt
      paintTimings.paint_entries = await page.evaluate(() => performance.getEntriesByType('paint')
        .map(entry => ({name:entry.name,start_ms:Math.round(entry.startTime)})))
      await page.screenshot({ path: path.join(output, `${layout}-initial.png`), fullPage: !captureOnly })
      console.error(`[builder-browser-feedback] ${layout}:initial:captured`)
      if (captureOnly) {
        sample.authoritative_data_settled = authoritativeDataSettled
        sample.observed_materialization = await readMaterialization()
        continue
      }

      if (formContract?.checks.length) {
        sample.form_contract_id = formContract.contract_id
        sample.form_contract_checks = []
        for (const check of formContract.checks) {
          const result = await observeFormContract(page, check, {
            runtimeOrigin: authoritativeRuntimeOrigin, clientOrigin: new URL(client).origin, timeout: interactionTimeoutMs,
          })
          sample.form_contract_checks.push(result)
          if (result.status !== 'passed') {
            sample.authoritative_data_settled = authoritativeDataSettled
            throw new Error(`Required form journey ${check.ref}: ${result.message}`)
          }
        }
      }

      const disposableRecords = []
      let commandJourneyError = null
      try {
        for (const step of commandSequence) {
          const workflow = recordEditorWorkflows.get(step.command)
          if (workflow) {
            const created = await ensureRecordEditorRow(page, sample, workflow, layout)
            if (created) disposableRecords.push(created)
          }
          const createdRecord = disposableRecords.find(item => item.workflow.open_command === step.command)
          const command = commandLocator(page, step.command, createdRecord?.marker || null)
          await command.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
          await command.click({ timeout: interactionTimeoutMs })
          if (step.option) {
            const option = page.locator(`[data-command-option="${step.option}"]`).filter({ visible: true }).first()
            await option.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
            await option.click({ timeout: interactionTimeoutMs })
          }
          sample.checks.push({ kind: 'command-sequence', command: step.command, option: step.option })
          const activeModal = page.locator('ion-modal.show-modal').last()
          if (recordEditorCommands.has(step.command)) {
            try {
              await activeModal.waitFor({ state: 'visible', timeout: interactionTimeoutMs })
            } catch {
              sample.hard_failures.push(`Record editor command ${step.command} did not open a modal`)
            }
          }
          if (await activeModal.count()) {
            const activeModalId = await activeModal.getAttribute('id')
            const inspectedModal = activeModalId
              ? page.locator(`ion-modal#${activeModalId}`)
              : activeModal
            if (recordEditorCommands.has(step.command)) {
              try {
                await page.waitForFunction(command => {
                  const modal = [...document.querySelectorAll('ion-modal.show-modal')].at(-1)
                  if (!modal) return false
                  const controls = [...modal.querySelectorAll('input, textarea, select, ion-select, ion-toggle')]
                    .filter(element => {
                      const style = getComputedStyle(element)
                      return element.getClientRects().length > 0
                        && style.visibility !== 'hidden'
                        && style.display !== 'none'
                    })
                  const populated = controls.filter(element => {
                    if ('checked' in element && element.checked) return true
                    const value = 'value' in element ? element.value : element.getAttribute('value')
                    return value !== undefined && value !== null && String(value).trim() !== ''
                  })
                  const enabled = controls.filter(element => (
                    !element.hasAttribute('disabled')
                    && element.getAttribute('aria-disabled') !== 'true'
                  ))
                  return controls.length > 0 && populated.length > 0 && enabled.length > 0
                }, step.command, { timeout: interactionTimeoutMs })
              } catch {
                sample.hard_failures.push(
                  `Record editor opened by ${step.command} did not hydrate an editable record`,
                )
              }
            }
            const modalDiagnostics = await inspectedModal.evaluate(element => {
              const visible = child => {
                const style = getComputedStyle(child)
                return child.getClientRects().length > 0
                  && style.visibility !== 'hidden'
                  && style.display !== 'none'
              }
              const widgets = [...element.querySelectorAll('[data-webui-widget-id]')].filter(visible)
              const controls = [...element.querySelectorAll('input, textarea, select, ion-select, ion-toggle')]
                .filter(visible)
              const populatedControls = controls.filter(control => {
                if ('checked' in control && control.checked) return true
                const value = 'value' in control ? control.value : control.getAttribute('value')
                return value !== undefined && value !== null && String(value).trim() !== ''
              })
              return {
                id: element.id || null,
                schema: Boolean(element.querySelector('ada-schema-modal')),
                title: String(element.querySelector('ion-title')?.textContent || '').replace(/\s+/g, ' ').trim(),
                visible_widget_ids: widgets
                  .map(widget => widget.getAttribute('data-webui-widget-id'))
                  .filter(Boolean),
                control_count: controls.length,
                populated_control_count: populatedControls.length,
              }
            })
            sample.checks.push({
              kind: 'modal-surface',
              command: step.command,
              ...modalDiagnostics,
            })
            if (modalDiagnostics.schema && !modalDiagnostics.visible_widget_ids.length) {
              sample.hard_failures.push(
                `Schema modal opened by ${step.command} has no visible widgets`,
              )
            }
            await page.screenshot({
              path: path.join(output, `${layout}-command-${step.command}.png`),
              fullPage: true,
            })
            const schemaClose = inspectedModal.locator('ada-schema-modal ion-header ion-button').last()
            if (await schemaClose.count()) {
              await schemaClose.click({ timeout: interactionTimeoutMs })
            } else {
              await page.keyboard.press('Escape')
            }
            try {
              await inspectedModal.waitFor({ state: 'hidden', timeout: interactionTimeoutMs })
              await page.waitForTimeout(200)
            } catch {
              sample.hard_failures.push(`Modal opened by ${step.command} did not close after inspection`)
            }
          }
          authoritativeDataSettled = await waitForAuthoritativeData(
            page,
            sample,
            `command:${step.command}`,
          ) && authoritativeDataSettled
        }
      } catch (error) {
        commandJourneyError = error
      } finally {
        for (const created of [...disposableRecords].reverse()) {
          try {
            await cleanupDisposableRecord(page, sample, created)
            authoritativeDataSettled = await waitForAuthoritativeData(
              page,
              sample,
              `cleanup:${created.workflow.open_command}`,
            ) && authoritativeDataSettled
          } catch (error) {
            sample.hard_failures.push(
              `Disposable record cleanup failed: ${String(error?.message || error)}`,
            )
          }
        }
      }
      if (commandJourneyError) throw commandJourneyError

      const selectableSelector = [
        'tr.row-selectable',
        'tr.is-selectable',
        'button.note-card-main',
        'ion-item.collection-focus-item:not([disabled])',
        '.tree-widget__node.is-selectable',
      ].join(', ')

      let compactSelectionRegion = null
      const activeModal = page.locator('ion-modal.show-modal').last()
      const interactionRoot = await activeModal.count() ? activeModal : page
      if (layout === 'compact') {
        const compactTriggers = interactionRoot.locator('.layout-region-trigger, ada-workspace-layout .panel-switcher > button')
        const compactTriggerCount = await compactTriggers.count()
        if (compactTriggerCount) {
          for (let triggerIndex = 0; triggerIndex < compactTriggerCount; triggerIndex += 1) {
            const trigger = compactTriggers.nth(triggerIndex)
            if (!(await trigger.isVisible())) continue
            const controlledId = await trigger.getAttribute('aria-controls')
            const disclosedRegion = () => controlledId
              ? interactionRoot.locator(`[id=${JSON.stringify(controlledId)}]`).filter({ visible: true }).first()
              : interactionRoot.locator('ada-layout-region.is-open').first()
            if ((await trigger.getAttribute('aria-expanded')) !== 'true') {
              await trigger.click({ timeout: interactionTimeoutMs })
              await page.waitForTimeout(250)
            }
            const openRegion = disclosedRegion()
            if ((await trigger.getAttribute('aria-expanded')) !== 'true' || !(await openRegion.count())) {
              sample.hard_failures.push(`Compact disclosure ${triggerIndex + 1} did not open its semantic region`)
              continue
            }
            if (triggerIndex === 0) {
              sample.checks.push({ kind: 'compact-region-disclosure', count: compactTriggerCount })
              await page.screenshot({ path: path.join(output, `${layout}-disclosure.png`), fullPage: true })
            }
            const close = openRegion.locator('.layout-region__header button, .panel-header button').first()
            if (await close.count()) {
              await close.click({ timeout: interactionTimeoutMs })
              await page.waitForTimeout(150)
              if ((await trigger.getAttribute('aria-expanded')) !== 'false') {
                sample.hard_failures.push(`Compact disclosure ${triggerIndex + 1} did not close`)
              } else if (!(await trigger.evaluate(element => element === document.activeElement))) {
                sample.hard_failures.push(`Compact disclosure ${triggerIndex + 1} did not restore trigger focus`)
              } else {
                await trigger.click({ timeout: interactionTimeoutMs })
                await page.waitForTimeout(150)
                if ((await trigger.getAttribute('aria-expanded')) !== 'true') {
                  sample.hard_failures.push(`Compact disclosure ${triggerIndex + 1} did not reopen`)
                }
              }
            }
            const reopened = disclosedRegion()
            try {
              await reopened.locator(selectableSelector).filter({ visible: true }).first()
                .waitFor({ state: 'visible', timeout: Math.min(timeoutMs, 5_000) })
            } catch {
              // Empty collections are valid and remain visible for diagnostics.
            }
            const isCollectionRegion = (await reopened.getAttribute('data-region-role')) === 'collection'
            const candidates = isCollectionRegion
              ? reopened.locator(selectableSelector)
              : reopened.locator('__adaos_no_primary_selection__')
            const candidateCount = await candidates.count()
            let hasVisibleCandidate = false
            for (let index = 0; index < candidateCount; index += 1) {
              if (await candidates.nth(index).isVisible()) {
                hasVisibleCandidate = true
                break
              }
            }
            if (hasVisibleCandidate) {
              compactSelectionRegion = reopened
              break
            }
            if (triggerIndex < compactTriggerCount - 1 && await close.count()) {
              await reopened.locator('.layout-region__header button, .panel-header button').first().click({ timeout: interactionTimeoutMs })
              await page.waitForTimeout(150)
            } else {
              compactSelectionRegion = reopened
            }
          }
        }
      }

      const collectionRegions = interactionRoot.locator(
        'ada-layout-region[data-region-role="collection"], .workspace-panel[data-region-role="collection"]',
      ).filter({ visible: true })
      let selectableItems = collectionRegions.locator(selectableSelector)
      if (compactSelectionRegion) selectableItems = compactSelectionRegion.locator(selectableSelector)
      const selectableCount = await selectableItems.count()
      const selectableCandidates = []
      for (let index = 0; index < selectableCount; index += 1) {
        const item = selectableItems.nth(index)
        if (!(await item.isVisible())) continue
        selectableCandidates.push({
          index,
          selected: (await item.getAttribute('aria-selected')) === 'true'
            || (await item.getAttribute('aria-current')) === 'true'
            || (await item.getAttribute('aria-current')) === 'step'
            || (await item.getAttribute('class') || '').split(/\s+/).some(value => (
              value === 'row-selected' || value === 'is-selected'
            )),
        })
      }
      // A preselected first row is common for master/detail tables. Exercise an
      // actual transition whenever another visible candidate exists; clicking
      // the already selected row produces a misleading green browser receipt.
      selectableCandidates.sort((left, right) => Number(left.selected) - Number(right.selected))
      let selectionAttempts = 0
      for (const candidate of selectableCandidates.slice(0, 3)) {
        selectionAttempts += 1
        const item = selectableItems.nth(candidate.index)
        console.error(`[builder-browser-feedback] ${layout}:selection:${candidate.index + 1}:start`)
        const visibleModalCountBefore = await page.locator('ion-modal.show-modal:visible').count()
        const before = await item.evaluate(element => ({
          ariaSelected: element.getAttribute('aria-selected'),
          ariaCurrent: element.getAttribute('aria-current'),
          className: element.getAttribute('class') || '',
          relatedRows: document.querySelectorAll('tr.row-related').length,
        }))
        try {
          // System update notices may arrive after the initial page dismissal.
          // Clear them again at the interaction boundary so an unrelated
          // platform overlay cannot invalidate candidate selection evidence.
          await dismissSystemOverlays(page, sample)
          await item.focus({ timeout: interactionTimeoutMs })
          await item.click({ timeout: interactionTimeoutMs })
        } catch (firstError) {
          try {
            await dismissSystemOverlays(page, sample, { waitMs: Math.min(interactionTimeoutMs, 1_000) })
            await item.focus({ timeout: interactionTimeoutMs })
            await item.click({ timeout: interactionTimeoutMs })
          } catch (retryError) {
            sample.hard_failures.push(
              `Primary selection could not be activated: ${String(retryError?.message || retryError)}`,
            )
            sample.diagnostics.push({
              kind: 'primary-selection-retry',
              first_error: String(firstError?.message || firstError),
            })
            console.error(`[builder-browser-feedback] ${layout}:selection:${candidate.index + 1}:failed`)
            break
          }
        }
        await page.waitForTimeout(250)
        const visibleModalsAfter = page.locator('ion-modal.show-modal:visible')
        const visibleModalCountAfter = await visibleModalsAfter.count()
        const openedDetailModal = visibleModalCountAfter > visibleModalCountBefore
        const after = await item.evaluate(element => ({
          ariaSelected: element.getAttribute('aria-selected'),
          ariaCurrent: element.getAttribute('aria-current'),
          className: element.getAttribute('class') || '',
          relatedRows: document.querySelectorAll('tr.row-related').length,
        }))
        const declaresSelection = before.ariaSelected !== null
          || /(^|\s)(row-selectable|is-selectable)(\s|$)/.test(before.className)
        const becameSelected = after.ariaSelected === 'true'
          || after.ariaCurrent === 'true'
          || after.ariaCurrent === 'step'
          || /(^|\s)(row-selected|is-selected)(\s|$)/.test(after.className)
        if (declaresSelection && !becameSelected && !openedDetailModal) {
          sample.hard_failures.push('Primary selection activated without an observable selected state')
        }
        if (
          !candidate.selected
          && !openedDetailModal
          && JSON.stringify(before) === JSON.stringify(after)
        ) {
          sample.hard_failures.push('Primary selection did not change selection or relationship emphasis state')
        }
        authoritativeDataSettled = await waitForAuthoritativeData(
          page,
          sample,
          'primary-selection',
        ) && authoritativeDataSettled
        sample.checks.push({
          kind: 'primary-selection',
          count: selectableCount,
          candidate_index: candidate.index,
          was_selected: candidate.selected,
          became_selected: becameSelected,
          opened_detail_modal: openedDetailModal,
          related_rows_before: before.relatedRows,
          related_rows_after: after.relatedRows,
        })
        await page.screenshot({ path: path.join(output, `${layout}-selection.png`), fullPage: true })
        console.error(`[builder-browser-feedback] ${layout}:selection:${candidate.index + 1}:captured`)
        if (openedDetailModal) {
          const detailModal = visibleModalsAfter.last()
          const close = detailModal.locator([
            'ada-schema-modal ion-header ion-button',
            'ion-header ion-button',
            '[aria-label="Close"]',
            '[aria-label="Закрыть"]',
          ].join(', ')).filter({ visible: true }).last()
          if (await close.count()) {
            try {
              await dismissSystemOverlays(page, sample)
              await close.click({ timeout: interactionTimeoutMs })
            } catch (firstError) {
              await dismissSystemOverlays(page, sample, { waitMs: Math.min(interactionTimeoutMs, 1_000) })
              try {
                await close.click({ timeout: interactionTimeoutMs })
              } catch (retryError) {
                sample.diagnostics.push({
                  kind: 'detail-modal-close-retry',
                  first_error: String(firstError?.message || firstError),
                  retry_error: String(retryError?.message || retryError),
                })
                await page.keyboard.press('Escape')
              }
            }
          } else await page.keyboard.press('Escape')
          try {
            await detailModal.waitFor({ state: 'hidden', timeout: interactionTimeoutMs })
          } catch {
            sample.hard_failures.push('Detail modal opened by primary activation did not close after inspection')
          }
          break
        }
        // Relationship-emphasis tables need more than a generic selection
        // proof: exercise up to three parents until a related child becomes
        // observable. Ordinary collections remain bounded to the same limit.
        if (after.relatedRows > 0 || selectionAttempts >= 3) break
        if (layout === 'compact') {
          const overlayRegion = interactionRoot.locator([
            'ada-layout-region.is-open[data-region-role="detail"]',
            'ada-layout-region.is-open[data-region-role="inspector"]',
          ].join(', ')).filter({ visible: true }).last()
          if (await overlayRegion.count()) {
            const close = overlayRegion.locator('.layout-region__header button').first()
            if (await close.count()) {
              await close.click({ timeout: interactionTimeoutMs })
              await page.waitForTimeout(150)
            }
          }
        }
      }

      const semanticTabList = interactionRoot.locator(
        '[data-webui-widget-type="navigation.tabs"] [role="tablist"]',
      ).filter({ visible: true }).first()
      const semanticTabs = semanticTabList.locator('[role="tab"]')
      const tabDescriptors = await semanticTabs.evaluateAll(elements => elements
        .filter(element => element.getClientRects().length > 0)
        .slice(0, 12)
        .map(element => ({
          widget: element.closest('[data-webui-widget-id]')?.getAttribute('data-webui-widget-id'),
          id: element.id,
          command: element.getAttribute('data-command-id'),
          controls: element.getAttribute('aria-controls'),
          name: element.getAttribute('aria-label') || String(element.textContent || '').replace(/\s+/g, ' ').trim(),
        })))
      let activatedTabCount = 0
      for (let index = 0; index < tabDescriptors.length; index += 1) {
        const descriptor = tabDescriptors[index]
        const owner = descriptor.widget
          ? interactionRoot.locator(`[data-webui-widget-id=${JSON.stringify(descriptor.widget)}]`)
          : semanticTabList
        const identity = [['id', descriptor.id], ['data-command-id', descriptor.command],
          ['aria-controls', descriptor.controls]].find(([, value]) => value)
        const stableTab = identity
          ? owner.locator(`[role="tab"][${identity[0]}=${JSON.stringify(identity[1])}]`).filter({visible: true})
          : owner.getByRole('tab', {name: descriptor.name, exact: true})
        // A responsive rail can move a tab into overflow after it was observed.
        // Snapshot the handle before checking its state and never fall through to a new index.
        const handles = await stableTab.elementHandles()
        if (handles.length !== 1) {
          sample.warnings.push(`Semantic tab ${index + 1} is no longer uniquely visible`)
          continue
        }
        const [handle] = handles
        if (!await handle.evaluate(element => element.isConnected && !element.disabled
            && element.getAttribute('aria-disabled') !== 'true')) continue
        console.error(`[builder-browser-feedback] ${layout}:tab:${index + 1}:start`)
        try {
          await handle.focus()
          await handle.press('Enter', { timeout: interactionTimeoutMs })
        } catch (error) {
          sample.hard_failures.push(
            `Semantic tab ${index + 1} could not be activated: ${String(error?.message || error)}`,
          )
          console.error(`[builder-browser-feedback] ${layout}:tab:${index + 1}:failed`)
          continue
        }
        activatedTabCount += 1
        authoritativeDataSettled = await waitForAuthoritativeData(
          page,
          sample,
          `tab:${index + 1}`,
        ) && authoritativeDataSettled
        const selected = await stableTab.evaluateAll(elements => elements.length === 1
          && elements[0].getAttribute('aria-selected') === 'true')
        if (!selected) {
          sample.hard_failures.push(`Semantic tab ${index + 1} did not become selected`)
        }
        if (index < 6) {
          await page.screenshot({ path: path.join(output, `${layout}-tab-${index + 1}.png`), fullPage: true })
        }
        console.error(`[builder-browser-feedback] ${layout}:tab:${index + 1}:captured`)
      }
      if (tabDescriptors.length) {
        sample.checks.push({ kind: 'semantic-tabs', count: activatedTabCount, discovered: tabDescriptors.length })
      }

      for (const navigation of localStackNavigation) {
        const rail = interactionRoot.locator(`[data-webui-widget-id="${navigation.widget_id}"]`).first()
        const drawer = interactionRoot.locator(`[data-region-trigger="${navigation.area}"]`).filter({visible: true}).first()
        for (const id of navigation.commands) {
          if (!(await rail.isVisible()) && await drawer.isVisible()) await drawer.click({timeout: interactionTimeoutMs})
          const command = `[data-command-id="${id}"]`
          const button = rail.locator(command).first()
          // Ionic moves initial ARIA attributes inside the button's shadow tree.
          const current = '[aria-current="page"]'
          const selected = rail.locator(`${command}${current}, ${command} ${current}`).first()
          if (!(await button.isVisible()) || await button.isDisabled()
            || await button.getAttribute('disabled') !== null || await button.getAttribute('aria-disabled') === 'true') continue
          if (!(await selected.count())) await button.click({timeout: interactionTimeoutMs})
          try {
            await selected.waitFor({state: 'attached', timeout: interactionTimeoutMs})
          } catch {
            sample.hard_failures.push(`Workspace navigation ${id} did not become selected`)
            continue
          }
          if (await drawer.isVisible() && await drawer.getAttribute('aria-expanded') === 'true') {
            await drawer.click({timeout: interactionTimeoutMs})
          }
          authoritativeDataSettled = await waitForAuthoritativeData(page, sample, `workspace:${id}`) && authoritativeDataSettled
          const rendererFailures = await interactionRoot.locator(
            '[data-webui-render-state="error"]:visible, [data-webui-render-state="unsupported"]:visible',
          ).evaluateAll(elements => elements.map(element => ({
            id: element.getAttribute('data-webui-widget-id') || element.getAttribute('data-webui-widget-type'),
            text: String(element.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 500),
          })))
          for (const failure of rendererFailures) {
            sample.hard_failures.push(`Workspace ${id}: widget ${failure.id || 'unknown'} failed to render: ${failure.text}`)
          }
          sample.checks.push({kind: 'workspace-screen', widget: navigation.widget_id, command: id,
            renderer_failures: rendererFailures})
          await page.screenshot({path: path.join(output, `${layout}-workspace-${id}.png`), fullPage: true})
        }
      }
      sample.authoritative_data_settled = authoritativeDataSettled

      const diagnostics = await page.evaluate(patternSources => {
        const visible = element => {
          const style = getComputedStyle(element)
          return element.getClientRects().length > 0 && style.visibility !== 'hidden' && style.display !== 'none'
        }
        const activeModal = [...document.querySelectorAll('ion-modal.show-modal')].filter(visible).at(-1)
        const diagnosticRoot = activeModal || document
        const widgetIds = [...diagnosticRoot.querySelectorAll('[data-webui-widget-id]')]
          .filter(visible)
          .map(element => element.getAttribute('data-webui-widget-id'))
          .filter(Boolean)
        const unlabeled = [...diagnosticRoot.querySelectorAll('button, a[href], input, select, textarea, [role="button"]')]
          .filter(visible)
          .filter(element => {
            const text = String(element.innerText || element.value || '').trim()
            const labels = 'labels' in element && element.labels ? element.labels.length : 0
            return !text
              && !labels
              && !element.getAttribute('aria-label')
              && !element.getAttribute('aria-labelledby')
              && !element.getAttribute('title')
              && !element.getAttribute('placeholder')
          })
          .slice(0, 24)
          .map(element => ({
            tag: element.tagName.toLowerCase(),
            role: element.getAttribute('role'),
            widget: element.closest('[data-webui-widget-id]')?.getAttribute('data-webui-widget-id') || null,
          }))
        const rendererFailures = [...diagnosticRoot.querySelectorAll(
          '[data-webui-render-state="error"], [data-webui-render-state="unsupported"]',
        )].map(element => ({
          id: element.getAttribute('data-webui-widget-id'),
          type: element.getAttribute('data-webui-widget-type'),
          state: element.getAttribute('data-webui-render-state'),
          text: String(element.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 500),
        }))
        const visibleRegionElements = [...diagnosticRoot.querySelectorAll(
          'ada-layout-region[data-region-role]',
        )].filter(visible)
        const visibleRegions = visibleRegionElements.map(element => {
            const box = element.getBoundingClientRect()
            const gridBox = element.closest('.desktop-grid')?.getBoundingClientRect()
            return {
              id: element.getAttribute('data-region-id'),
              role: element.getAttribute('data-region-role'),
              compact_presentation: element.getAttribute('data-compact-presentation'),
              top: box.top,
              bottom: box.bottom,
              width: box.width,
              grid_width: gridBox?.width || null,
            }
          })
        const bodyRoles = new Set(['collection', 'main', 'detail', 'inspector'])
        const toolbarAfterBody = visibleRegionElements.some(toolbar => {
          if (toolbar.getAttribute('data-region-role') !== 'toolbar') return false
          const grid = toolbar.closest('.desktop-grid')
          if (!grid) return false
          const toolbarTop = toolbar.getBoundingClientRect().top
          return visibleRegionElements.some(region => (
            region.closest('.desktop-grid') === grid
            && bodyRoles.has(region.getAttribute('data-region-role'))
            && toolbarTop > region.getBoundingClientRect().top + 2
          ))
        })
        const bodyText = String(diagnosticRoot.textContent || '')
        const blockingText = patternSources
          .map(source => new RegExp(source, 'i'))
          .filter(pattern => pattern.test(bodyText))
          .map(pattern => pattern.source)
        const currentItems = [...diagnosticRoot.querySelectorAll('.collection-item-current')]
          .filter(visible)
          .map(element => ({
            ariaCurrent: element.getAttribute('aria-current'),
            weight: getComputedStyle(element.querySelector('.title, .note-card-title') || element).fontWeight,
          }))
        const disabledItems = [...diagnosticRoot.querySelectorAll(
          '.collection-focus-item[disabled], .collection-focus-item[aria-disabled="true"], .collection-focus-item.item-disabled',
        )]
          .filter(visible)
          .map(element => ({
            disabled: ('disabled' in element && Boolean(element.disabled))
              || element.hasAttribute('disabled')
              || element.getAttribute('aria-disabled') === 'true'
              || element.classList.contains('item-disabled'),
            tabIndex: element.tabIndex,
            // A native disabled button can still report tabIndex=0, but Tab skips it.
            keyboardFocusable: !element.matches(':disabled') && element.tabIndex >= 0,
          }))
        return {
          current_scenario: window.__ADAOS_DEBUG_STATE__?.()?.sync?.materialization?.currentScenario || null,
          viewport_width: innerWidth,
          document_width: document.documentElement.scrollWidth,
          viewport_height: innerHeight,
          document_height: document.documentElement.scrollHeight,
          visible_widget_ids: [...new Set(widgetIds)].slice(0, 160),
          visible_widget_count: widgetIds.length,
          unlabeled_interactives: unlabeled,
          renderer_failures: rendererFailures,
          visible_regions: visibleRegions,
          toolbar_after_body: Boolean(toolbarAfterBody),
          blocking_text: blockingText,
          current_items: currentItems,
          disabled_items: disabledItems,
        }
      }, blockingTextPatterns.map(pattern => pattern.source))
      sample.diagnostics = diagnostics
      sample.runtime_debug = await page.evaluate(() => {
        const events = window.__ADAOS_RUNTIME_DEBUG__?.get?.()
        if (!Array.isArray(events)) return []
        return events
          .filter(event => String(event?.kind || '').startsWith('page_data.'))
          .slice(-160)
          .map(event => ({
            seq: event.seq,
            ts: event.ts,
            level: event.level,
            kind: event.kind,
            details: event.details,
          }))
      })
      if (diagnostics.current_scenario !== scenario) {
        sample.hard_failures.push(`Expected scenario ${scenario}, got ${diagnostics.current_scenario || 'none'}`)
      }
      if (!diagnostics.visible_widget_count) sample.hard_failures.push('No visible WebUI widgets')
      if (diagnostics.document_width > diagnostics.viewport_width + 2) {
        sample.hard_failures.push(
          `Page overflows horizontally: ${diagnostics.document_width}px > ${diagnostics.viewport_width}px`,
        )
      }
      if (layout === 'compact') {
        const underfilled = diagnostics.visible_regions.filter(region => (
          region.compact_presentation === 'stack'
          && region.grid_width
          && region.width < region.grid_width * 0.8
        ))
        if (underfilled.length) {
          sample.hard_failures.push(
            `Compact stack regions do not fill the layout column: ${underfilled.map(region => region.id || region.role).join(', ')}`,
          )
        }
      }
      for (const pattern of diagnostics.blocking_text) {
        sample.hard_failures.push(`Blocking runtime message is visible: ${pattern}`)
      }
      if (diagnostics.unlabeled_interactives.length) {
        sample.warnings.push(`${diagnostics.unlabeled_interactives.length} visible interactive controls have no accessible name`)
      }
      if (diagnostics.current_items.some(item => item.ariaCurrent !== 'step' || Number.parseInt(item.weight, 10) < 600)) {
        sample.hard_failures.push('A current collection item lacks aria-current=step or a visible emphasis')
      }
      if (diagnostics.disabled_items.some(item => !item.disabled || item.keyboardFocusable)) {
        sample.hard_failures.push('A disabled collection item remains enabled or keyboard-focusable')
      }
      if (diagnostics.current_items.length || diagnostics.disabled_items.length) {
        sample.checks.push({
          kind: 'current-disabled-collection-semantics',
          current: diagnostics.current_items.length,
          disabled: diagnostics.disabled_items.length,
        })
      }
      for (const failure of diagnostics.renderer_failures) {
        sample.hard_failures.push(
          `Widget ${failure.id || failure.type || 'unknown'} is ${failure.state}: ${failure.text || 'no diagnostics'}`,
        )
      }
      if (diagnostics.toolbar_after_body) {
        sample.hard_failures.push('Semantic toolbar is rendered after the primary content region')
      }
      await page.screenshot({ path: path.join(output, `${layout}.png`), fullPage: true })
      console.error(`[builder-browser-feedback] ${layout}:complete`)
    } catch (error) {
      sample.hard_failures.push(String(error?.message || error))
      try {
        await page.screenshot({ path: path.join(output, `${layout}-failure.png`), fullPage: true })
      } catch {}
    } finally {
      await Promise.allSettled(responseDiagnosticTasks)
      sample.performance = readPerformance(observedReads.map(({startedAt,...row}) => row), paintTimings,
        performanceBudgetsForProfile(process.env.ADAOS_E2E_PERFORMANCE_PROFILE || 'strict'))
      reportPerformanceFindings(sample, spaceKind)
      sample.client_assets.sort((a, b) => a.path.localeCompare(b.path) || String(a.digest).localeCompare(String(b.digest)))
      const trace = `private-trace-${layout}.zip`
      await context.tracing.stop({path: path.join(output, trace)})
      sample.trace = {path: trace, visibility: 'private_local', format: 'playwright-trace'}
      await context.close()
    }
  }
} finally {
  await browser.close()
}

function isOptionalLoopbackDiscoveryProbe(failure) {
  return failure.status === 0 && isOptionalLocalDiscoveryRequest(failure)
}

for (const sample of report.samples) {
  for (const origin of sample.foreign_api_origins) {
    sample.hard_failures.push(
      `Unexpected API authority ${origin}; expected ${authoritativeRuntimeOrigin}`,
    )
  }
  for (const error of sample.page_errors) sample.hard_failures.push(`Page error: ${error}`)
  let expectedRefusedConsoleErrors = sample.request_failures.filter(failure => (
    isOptionalLoopbackDiscoveryProbe(failure)
    && failure.error === 'net::ERR_CONNECTION_REFUSED'
  )).length
  // The regional lifecycle watcher is supplemental for an already materialized
  // local DEV workspace. Keep its failure in the receipt without rejecting the
  // independently observed local data and controls.
  const optionalLifecycleDisconnects = new Set(spaceKind === 'development'
    && ['localhost', '127.0.0.1', '[::1]'].includes(new URL(hub).hostname)
    && sample.runtime_identity && sample.observed_materialization && sample.authoritative_data_settled
    ? sample.request_failures.filter(failure => failure.status === 0 && failure.method === 'GET'
      && failure.error === 'net::ERR_CONNECTION_CLOSED'
      && isAdmittedPlatformControlRequest(new URL(failure.url)))
    : [])
  let expectedLifecycleConsoleErrors = optionalLifecycleDisconnects.size
  for (const error of sample.console_errors) {
    if (/^Failed to load resource: the server responded with a status of (401|404)/i.test(error)) {
      sample.warnings.push(`Browser bootstrap resource warning: ${error}`)
    } else if (/^Failed to load resource: net::ERR_CONNECTION_REFUSED/i.test(error)
      && expectedRefusedConsoleErrors > 0) {
      expectedRefusedConsoleErrors -= 1
      sample.warnings.push(`Expected local bootstrap probe: ${error}`)
    } else if (error === 'Failed to load resource: net::ERR_CONNECTION_CLOSED' && expectedLifecycleConsoleErrors > 0) {
      expectedLifecycleConsoleErrors -= 1
      sample.warnings.push(`Local DEV lifecycle observation disconnected: ${error}`)
    } else {
      sample.hard_failures.push(`Console error: ${error}`)
    }
  }
  for (const failure of sample.request_failures) {
    const target = new URL(failure.url)
    const expectedDevBootstrapMiss = failure.status === 404 && target.pathname === '/runtime-config.json'
    const expectedAuthProbe = failure.status === 401
      && target.pathname === '/api/node/status'
      && target.searchParams.get('profile') === 'probe'
    const browserCancelledRequest = failure.status === 0 && failure.error === 'net::ERR_ABORTED'
    const optionalLoopbackDiscoveryProbe = isOptionalLoopbackDiscoveryProbe(failure)
    if (optionalLifecycleDisconnects.has(failure)) {
      sample.warnings.push(`Local DEV lifecycle observation disconnected: ${failure.method} ${failure.url}`)
    } else if (expectedDevBootstrapMiss || expectedAuthProbe || browserCancelledRequest || optionalLoopbackDiscoveryProbe) {
      sample.warnings.push(`Expected local bootstrap probe: HTTP ${failure.status} ${failure.method} ${failure.url}`)
    } else {
      sample.hard_failures.push(
        failure.status
          ? `HTTP ${failure.status} ${failure.method} ${failure.url}${formatToolFailureDiagnostic(failure.diagnostic)}`
          : `Request failed ${failure.method} ${failure.url}: ${failure.error || 'unknown error'}`,
      )
    }
  }
}
report.passed = report.samples.length === 2 && report.samples.every(sample => sample.hard_failures.length === 0)
const screenshots = (await fs.readdir(output))
  .filter(name => name.endsWith('.png'))
  .sort()
for (const name of screenshots) {
  const bytes = await fs.readFile(path.join(output, name))
  report[`${name.replace(/\.png$/, '').replace(/-/g, '_')}_sha256`] = `sha256:${crypto.createHash('sha256').update(bytes).digest('hex')}`
}
const safeReport = redactDiagnosticValue(report)
await fs.writeFile(path.join(output, 'report.json'), `${JSON.stringify(safeReport, null, 2)}\n`, 'utf8')
console.log(JSON.stringify(safeReport, null, 2))
if (!report.passed) process.exitCode = 1
