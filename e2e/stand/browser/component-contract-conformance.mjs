// Independent behavioral obligations on the real renderer; no compiler oracle.
import { chromium, expect as baseExpect } from '@playwright/test'
import fs from 'node:fs/promises'
import path from 'node:path'
import { installSystemOverlayDismissal, prototypeRowSelector, prototypeRowCommand, revealPrototypeWidget, prototypeFormRadioOption } from './prototype-navigation.mjs'
import { assertInvalidSubmissionGuard } from './prototype-validation-guard.mjs'
import { assertContractWriteProof } from './component-contract-write-proof.mjs'

const expect = baseExpect.configure({ timeout: 30_000 })
const scenario = process.env.ADAOS_E2E_SCENARIO_ID
const webspace = process.env.ADAOS_E2E_WEBSPACE_ID
const output = process.env.ADAOS_E2E_OUTPUT
if (process.env.ENV_TYPE !== 'dev' || !scenario?.startsWith('test_semantic_') || !webspace?.endsWith('-dev')) throw new Error('Owned DEV fixture required')
const source = JSON.parse(await fs.readFile(process.env.ADAOS_E2E_EXPECTED_WEBUI, 'utf8'))
const widgets = source.ui.application.desktop.pageSchema.widgets
const oracle = JSON.parse(process.env.ADAOS_E2E_CONTRACT_ORACLE || '{}')
const config = { collectionId: 'records-list', editorId: 'record-editor', openCommand: 'edit', saveCommand: 'save', mutationCommand: 'complete',
  recordId: 'record-1', rowText: 'First task', hiddenText: 'Second task', nameField: 'name', noteField: 'review_note', stateField: 'state',
  beforeState: 'open', afterState: 'done', afterChoice: 'Done', basePayload: { name: 'First task', state: 'open', team_id: 'team-1', review_note: '' }, ...oracle }
const collection = widgets.find(widget => widget.id === config.collectionId)
const dropWriteAcknowledgement = process.env.ADAOS_E2E_DROP_CONTRACT_WRITE_ACK === '1'
const recoverAfterReload = dropWriteAcknowledgement && process.env.ADAOS_E2E_CONTRACT_RELOAD_AFTER_WRITE === '1'
const report = { ok: false, scenario, webspace, modelCalls: 0, samples: [] }
const browser = await chromium.launch({ headless: true })
try {
  await fs.mkdir(output, { recursive: true })
  for (const [layout, viewport] of [['wide', { width: 1440, height: 1000 }], ['compact', { width: 390, height: 844 }]]) {
    const context = await browser.newContext({ viewport })
    await context.addInitScript(({ hub, token, subnet, webspace }) => {
      window.__ADAOS_DEBUG__ = true
      for (const [key, value] of Object.entries({ adaos_device_id: `contract-e2e:${webspace}`, adaos_webspace_id: webspace,
        adaos_hub_base: hub, adaos_local_hub_base: hub, adaos_try_local_hub: '1', adaos_hub_token: token,
        adaos_local_hub_url: hub, adaos_local_hub_token: token, adaos_local_subnet_id: subnet,
        adaos_selected_zone: 'lo', adaos_last_used_zone: 'lo', adaos_lang: 'en' })) localStorage.setItem(key, value)
    }, { hub: process.env.ADAOS_E2E_HUB_URL, token: process.env.ADAOS_E2E_HUB_TOKEN,
      subnet: process.env.ADAOS_E2E_SUBNET_ID, webspace })
    const page = await context.newPage()
    const sample = { layout, checks: [], errors: [], mutations: [] }
    let committedWrite
    let signalCommit
    const observedCommit = new Promise(resolve => { signalCommit = resolve })
    report.samples.push(sample)
    if (process.env.ADAOS_E2E_REJECT_CONTRACT_WRITES === '1') {
      sample.injectedFault = 'confirmed-command-always-rejected'
      await page.route('**/api/resources/operate', async route => {
        if (route.request().postDataJSON()?.context?.prototype_command_id === config.mutationCommand) {
          await route.fulfill({ status: 409, contentType: 'application/json', body: JSON.stringify({ ok: false, detail: 'injected_write_rejection' }) })
        } else await route.continue()
      })
    }
    if (dropWriteAcknowledgement) {
      sample.injectedFault = recoverAfterReload ? 'reload-after-lost-acknowledgement' : 'lost-committed-write-acknowledgement'
      if (recoverAfterReload) await page.route('**/api/resources/operation-outcome', route => route.abort('connectionreset'))
      await page.route('**/api/resources/operate', async route => {
        const body = route.request().postDataJSON()
        if (body?.context?.prototype_command_id !== config.mutationCommand || committedWrite) {
          await route.continue()
          return
        }
        const response = await route.fetch()
        if (!response.ok() || (await response.json()).ok !== true) {
          await route.fulfill({ response })
          return
        }
        committedWrite = body
        await route.abort('connectionreset')
        signalCommit()
      })
    }
    page.on('pageerror', error => sample.errors.push(String(error)))
    page.on('request', request => {
      if (new URL(request.url()).pathname === '/api/resources/operate') {
        const body = request.postDataJSON()
        sample.mutations.push({ operation: body.operation_id, command: body.context?.prototype_command_id,
          resource: body.resource_type, record: body.record_id, payload: body.payload })
      }
    })
    await installSystemOverlayDismissal(page, () => {})
    const url = new URL(process.env.ADAOS_E2E_CLIENT_URL)
    for (const [key, value] of Object.entries({ intent: 'webspace.open', zone: 'lo', subnet_id: process.env.ADAOS_E2E_SUBNET_ID,
      webspace_id: webspace, space_kind: 'development', expected_scenario_id: scenario, try_local_hub: '1' })) url.searchParams.set(key, value)
    const host = id => page.locator(`[data-webui-widget-id=${JSON.stringify(id)}]`).filter({ visible: true }).first()
    try {
      await page.goto(url.href, { waitUntil: 'domcontentloaded', timeout: 60_000 })
      await page.waitForFunction(expected => {
        const sync = window.__ADAOS_DEBUG_STATE__?.()?.sync
        return sync?.materializationReady && sync.materialization.currentScenario === expected
      }, scenario, { timeout: 60_000 })
      if (process.env.ADAOS_E2E_CONTRACT_COMPOSITION === 'tabs-settings-media') {
        // Expected behavior comes from the named fixture, not its emitted ABI.
        const tabs = host('prototype-sections')
        await expect(host('records-list')).toContainText('First task')
        await expect(host('teams-list')).toBeHidden()
        await tabs.locator('[data-command-id="teams"]').click()
        await expect(host('teams-list')).toContainText('Alpha')
        await expect(host('teams-list')).toContainText('Beta')
        await expect(host('records-list')).toBeHidden()
        await page.screenshot({ path: path.join(output, layout + '-teams.png'), fullPage: true })
        await tabs.locator('[data-command-id="queue"]').click()
        await expect(host('records-list')).toContainText('First task')
        sample.checks.push('tabs-switch-own-content-and-return')
        if (layout === 'compact') {
          await expect(host('records-list').locator('.table-wrap')).toHaveClass(/compact-cards/)
          const rowBounds = await host('records-list').locator(prototypeRowSelector(collection)).first().boundingBox()
          if (!rowBounds || rowBounds.x < 0 || rowBounds.x + rowBounds.width > viewport.width + 1) throw new Error('Compact record card is outside the viewport')
          sample.checks.push('compact-card-layout-within-viewport')
        }
        await revealPrototypeWidget(page, widgets, widgets.find(widget => widget.id === 'record-details'))
        const image = host('record-details').locator('ada-media-preview img').first()
        await expect(image).toBeVisible()
        await expect.poll(() => image.evaluate(element => element.complete && element.naturalWidth > 0)).toBe(true)
        sample.checks.push('selected-record-media-loaded')
        await page.screenshot({ path: path.join(output, layout + '-media.png'), fullPage: true })
        await revealPrototypeWidget(page, widgets, collection)
        await host('prototype-settings').locator('[data-command-id="preferences"]').click()
        const preferences = host('preferences-editor')
        await expect(preferences).toBeVisible()
        await expect(preferences.locator('input[type=checkbox]')).toBeChecked()
        await expect(preferences.locator('input[type=number]')).toHaveValue('7')
        await expect(preferences.locator('[data-command-id="save-preferences"]')).toBeVisible()
        await page.screenshot({ path: path.join(output, layout + '-preferences.png'), fullPage: true })
        await page.locator('ion-modal').filter({ visible: true }).last().getByRole('button', { name: /^Close$/ }).click()
        await expect(preferences).toBeHidden()
        await expect(host('records-list')).toContainText('First task')
        sample.checks.push('settings-opens-owned-typed-form-and-closes')
      }
      await revealPrototypeWidget(page, widgets, collection)
      const table = host(config.collectionId)
      await expect(table).toContainText(config.rowText)
      await expect(table).not.toContainText(config.hiddenText)
      sample.checks.push('permanent-scope')
      const query = host('queries-' + config.collectionId)
      const search = query.locator('input[type=search]')
      await search.fill('no-such-record')
      await expect(table).not.toContainText(config.rowText)
      await query.locator('.query-toolbar__reset').click()
      await expect(table).toContainText(config.rowText)
      await expect(table).not.toContainText(config.hiddenText)
      await expect(search).toHaveValue('')
      sample.checks.push('reset-preserves-scope')
      const row = table.locator(prototypeRowSelector(collection)).filter({ hasText: config.rowText }).first()
      await prototypeRowCommand(row, config.openCommand).click()
      const form = host(config.editorId)
      await expect(form).toBeVisible()
      const name = form.locator(`input[id="form-${config.editorId}-${config.nameField}"]`)
      const note = form.locator(`input[id="form-${config.editorId}-${config.noteField}"]`)
      await expect(name).toHaveValue(config.rowText)
      await expect(note).toHaveValue('')
      const complete = form.locator(`[data-command-id="${config.mutationCommand}"]`).locator('button').or(form.locator(`button[data-command-id="${config.mutationCommand}"]`)).first()
      if (process.env.ADAOS_E2E_GUARD_VALUE_CHANGED === '1') {
        await expect(complete).toBeEnabled()
        await (await prototypeFormRadioOption(form, config.stateField, config.afterState)).check()
        await expect(complete).toBeDisabled()
        await (await prototypeFormRadioOption(form, config.stateField, config.beforeState)).check()
        await expect(complete).toBeEnabled()
        sample.checks.push('changed-guard-domain', 'guard-reacts-to-draft-state')
      } else {
        await expect(complete).toBeDisabled()
        sample.checks.push('guard-rejected-draft')
      }
      await name.fill('')
      const save = form.locator(`[data-command-id="${config.saveCommand}"]`).locator('button').or(form.locator(`button[data-command-id="${config.saveCommand}"]`)).first()
      sample.invalidSubmissionMode = await assertInvalidSubmissionGuard({ button: save,
        error: form.locator('.field-error').first(), settle: async () => {}, mutationCount: () => sample.mutations.length })
      sample.checks.push('required-rejected-draft')
      await page.locator('ion-modal').filter({ visible: true }).last().getByRole('button', { name: /^(Close|Закрыть)$/ }).click()
      await expect(table).toContainText(config.rowText)
      await prototypeRowCommand(row, config.openCommand).click()
      // Dismissal suspends the owned session draft, not an explicit discard.
      await expect(name).toHaveValue('')
      await expect(note).toHaveValue('')
      await name.fill(config.rowText)
      sample.checks.push('dismissed-invalid-draft-retained-without-write')
      await note.fill('Contract approved')
      await expect(complete).toBeEnabled()
      await complete.click()
      const alert = page.locator('ion-alert').last()
      await expect(alert).toBeVisible()
      await alert.locator('button').first().click()
      await expect(page.locator('ion-alert')).toHaveCount(0)
      await expect(note).toHaveValue('Contract approved')
      if (sample.mutations.length !== 0) throw new Error('Cancel/invalid/confirmation cancel caused a mutation')
      sample.checks.push('cancel-and-confirmation-no-write')
      await page.locator('ion-modal').filter({ visible: true }).last().getByRole('button', { name: /^(Close|Закрыть)$/ }).click()
      await prototypeRowCommand(row, config.openCommand).click()
      await expect(note).toHaveValue('Contract approved')
      sample.checks.push('dismissed-owned-session-draft-retained')
      await note.fill('Contract approved')
      await complete.click()
      await expect(alert).toBeVisible()
      const completionPath = recoverAfterReload ? '/api/resources/operation-recovery'
        : dropWriteAcknowledgement ? '/api/resources/operation-outcome' : '/api/resources/operate'
      const pending = page.waitForResponse(response => {
        if (new URL(response.url()).pathname !== completionPath) return false
        const request = response.request().postDataJSON()
        return recoverAfterReload ? !!committedWrite?.resume_ref && request?.resume_ref === committedWrite.resume_ref
          : request?.context?.prototype_command_id === config.mutationCommand
      }, { timeout: 60_000 })
      void pending.catch(() => {})
      await alert.locator('button').last().click()
      if (recoverAfterReload) {
        await Promise.race([observedCommit, pending])
        if (!committedWrite?.resume_ref) throw new Error('The committed write did not retain a browser recovery reference')
        await page.reload({ waitUntil: 'domcontentloaded' })
      }
      const response = await pending
      const observedRequest = response.request().postDataJSON()
      const body = recoverAfterReload ? committedWrite : observedRequest
      if (dropWriteAcknowledgement && (!committedWrite?.idempotency_key
        || observedRequest.idempotency_key !== committedWrite.idempotency_key)) {
        throw new Error('The browser did not observe the exact committed intent after losing its acknowledgement')
      }
      if (recoverAfterReload) {
        const receipt = await response.json()
        if (receipt.status !== 'completed' || 'result' in receipt || 'payload' in observedRequest) {
          throw new Error('Reload recovery must acknowledge the committed write using only receipt references')
        }
      }
      const headers = Object.fromEntries(Object.entries(await response.request().allHeaders())
        .filter(([key]) => !['content-length', 'host', 'origin'].includes(key)))
      const readRecord = async () => {
        const queried = await context.request.post(`${process.env.ADAOS_E2E_HUB_URL}/api/resources/query`, {
          headers, data: { resource_type: collection.dataSource.resourceType, filters: { id: config.recordId } } })
        if (!queried.ok()) throw new Error('Independent persisted-record read failed')
        const result = await queried.json()
        return (result.items ?? result.records ?? []).find(item => item.id === config.recordId)
      }
      try {
        sample.writeProof = await assertContractWriteProof({ response, mutation: recoverAfterReload ? body : undefined,
          resourceType: collection.dataSource.resourceType,
          recordId: config.recordId, commandId: config.mutationCommand, expected: { [config.noteField]: 'Contract approved', [config.stateField]: config.afterState }, readRecord,
          reopen: async () => {
            await expect(page.locator('ion-modal').filter({ visible: true })).toHaveCount(0)
            await prototypeRowCommand(row, config.openCommand).click()
            await expect(note).toHaveValue('Contract approved')
            await expect(name).toHaveValue(config.rowText)
            const done = await prototypeFormRadioOption(form, config.stateField, config.afterState)
            await expect(done).toBeChecked()
            return { [config.noteField]: await note.inputValue(), [config.stateField]: await done.isChecked() ? config.afterState : config.beforeState }
          } })
        if (sample.mutations.length !== 1) throw new Error('Confirmation must cause exactly one write')
        sample.checks.push('confirmed-write-persisted-and-reopened')
        if (dropWriteAcknowledgement) sample.checks.push('lost-acknowledgement-reconciled-without-replay')
        if (recoverAfterReload) sample.checks.push('reload-recovered-exact-committed-intent')
      } finally {
        // Restore only this owned fixture through its declared save command.
        // Cleanup is evidence, not a claimed UI success, and never hides failure.
        if (body.resource_type !== collection.dataSource.resourceType || !body.resource_type.startsWith('prototype.')) throw new Error('Unsafe fixture restoration')
        const { resume_ref: _resumeRef, ...mutation } = body
        const restored = await context.request.post(`${process.env.ADAOS_E2E_HUB_URL}/api/resources/operate`, {
          headers, data: { ...mutation, context: { ...body.context, prototype_command_id: config.saveCommand }, expected_revision: null,
            idempotency_key: '', payload: config.basePayload } })
        if (!restored.ok() || (await restored.json()).ok !== true) throw new Error('Owned fixture restoration failed')
        const stored = await readRecord()
        if (stored?.[config.stateField] !== config.beforeState || stored[config.noteField] !== '' || stored[config.nameField] !== config.rowText) throw new Error('Restoration was not persisted')
        sample.cleanup = { ok: true, evidenceKind: 'stand_cleanup', record: stored }
      }
      if (sample.errors.length) throw new Error('Renderer page errors')
      sample.ok = true
    } catch (error) {
      sample.ok = false
      sample.error = String(error)
      await fs.writeFile(path.join(output, layout + '-body.txt'), await page.locator('body').innerText())
    }
    await page.screenshot({ path: path.join(output, layout + '.png'), fullPage: true })
    await context.close()
  }
  report.ok = report.samples.every(sample => sample.ok)
} finally {
  await browser.close()
  await fs.writeFile(path.join(output, 'result.json'), JSON.stringify(report, null, 2))
}
console.log(JSON.stringify({ ok: report.ok, samples: report.samples.map(({ layout, ok, error }) => ({ layout, ok, error })) }))
if (!report.ok) process.exitCode = 1
