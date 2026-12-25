// Observe the candidate Client without executing a domain mutation.
import assert from 'node:assert/strict'
import { randomBytes } from 'node:crypto'

const attribute = (name, value) => `[${name}=${JSON.stringify(value)}]`
const toolKey = name => String(name || '').replace(':', '.')
function includesInput(value, marker) {
  if (value === marker) return true
  return value !== null && typeof value === 'object' && Object.values(value).some(item => includesInput(item, marker))
}

export async function observeFormContract(page, check, { runtimeOrigin, clientOrigin, timeout }) {
  const owner = page.locator(attribute('data-webui-widget-id', check.widget_id)).filter({ visible: true }).first()
  const opener = owner.locator(attribute('data-command-id', check.command_id)).filter({ visible: true }).first()
  const modal = page.locator('ion-modal.show-modal').last()
  const form = modal.locator(attribute('data-webui-widget-id', check.form_id))
  const field = form.locator(`${attribute('data-webui-field-id', check.field_id)} input`).filter({ visible: true }).first()
  const calls = []
  const unexpected = []
  const pattern = '**/api/**'
  const marker = randomBytes(8).toString('hex')
  let phase = 'invalid'
  let step = 'open dialog'
  const intercept = async route => {
    const request = route.request()
    if (['GET', 'HEAD', 'OPTIONS'].includes(request.method())) return route.continue()
    const url = new URL(request.url())
    const responseHeaders = {
      'access-control-allow-origin': clientOrigin, 'access-control-allow-credentials': 'true',
    }
    const projectionDemand = (url.pathname === '/api/node/projection-demand/client' && request.method() === 'POST')
      || (/^\/api\/node\/projection-demand\/client\/[^/]+\/[^/]+$/.test(url.pathname) && request.method() === 'DELETE')
    if (url.origin === runtimeOrigin && projectionDemand) return route.continue()
    if (url.origin === runtimeOrigin && request.method() === 'POST'
        && /^\/api\/node\/yjs\/webspaces\/[^/]+\/invocation-context$/.test(url.pathname)) return route.continue()
    if (url.origin === runtimeOrigin && request.method() === 'POST' && url.pathname === '/api/node/ui/diagnostics') {
      return route.fulfill({ json: { ok: true }, headers: responseHeaders })
    }
    let payload
    try { payload = request.postDataJSON() } catch { payload = {} }
    if (url.origin === runtimeOrigin && url.pathname === '/api/tools/call' && request.method() === 'POST') {
      if (toolKey(payload?.tool) === toolKey(check.target)) {
        calls.push({ phase, includesInput: includesInput(payload?.arguments, marker) })
        const result = phase === 'accept' ? { ok: true } : {
          ok: false, error: 'qualification_refusal', message: 'Simulated form command refusal',
        }
        return route.fulfill({ json: { ok: true, result }, headers: responseHeaders })
      }
      if (payload?.intent === 'read') return route.continue()
    }
    unexpected.push(url.pathname)
    return route.abort('aborted')
  }
  await page.route(pattern, intercept)
  try {
    await opener.focus({ timeout })
    await opener.click({ timeout })
    step = 'focus the first editable field'
    await field.waitFor({ state: 'visible', timeout })
    await page.waitForFunction(node => node.getRootNode().activeElement === node, await field.elementHandle(), { timeout })
    step = 'move focus with Tab and Shift+Tab'
    await page.keyboard.press('Tab')
    assert.ok(await modal.evaluate(node => node.contains(document.activeElement)), 'Tab left the modal')
    assert.ok(!await field.evaluate(node => node.getRootNode().activeElement === node), 'Tab did not advance focus')
    await page.keyboard.press('Shift+Tab')
    assert.ok(await field.evaluate(node => node.getRootNode().activeElement === node), 'Shift+Tab did not return to the field')

    step = 'reject an empty required field before dispatch'
    await field.fill('')
    await field.press('Enter')
    await form.locator('.form-widget[data-invalid="true"]').waitFor({ state: 'visible', timeout })
    assert.equal(calls.length, 0, 'Invalid draft reached the submit binding')

    const submit = () => Promise.all([page.waitForResponse(item => {
      const url = new URL(item.url())
      if (url.origin !== runtimeOrigin || url.pathname !== '/api/tools/call') return false
      return item.request().method() === 'POST' && toolKey(item.request().postDataJSON()?.tool) === toolKey(check.target)
    }, { timeout }), field.press('Enter')])

    step = 'retain the draft after refusal'
    phase = 'refuse'
    await field.fill(marker)
    await submit()
    await form.and(page.locator('[data-webui-command-state="failed"]')).waitFor({ state: 'visible', timeout })
    assert.equal(await field.inputValue(), marker, 'Refusal discarded the draft')

    step = 'honor the accepted dismissal policy after success'
    phase = 'accept'
    await submit()
    if (check.close_on_success) {
      await form.waitFor({ state: 'hidden', timeout })
      step = 'restore focus after dismissal'
      await page.waitForFunction(({ widget_id, command_id }) => {
        let active = document.activeElement
        while (active?.shadowRoot?.activeElement) active = active.shadowRoot.activeElement
        let command = false
        for (let node = active; node; node = node.parentElement || node.getRootNode()?.host) {
          command ||= node.getAttribute('data-command-id') === command_id
          if (command && node.getAttribute('data-webui-widget-id') === widget_id) return true
        }
        return false
      }, check, { timeout })
    } else {
      await form.and(page.locator('[data-webui-command-state="completed"]')).waitFor({ state: 'visible', timeout })
      await page.keyboard.press('Escape')
      await form.waitFor({ state: 'hidden', timeout })
    }
    step = 'check one invocation per valid submission'
    assert.deepEqual(calls, [{ phase: 'refuse', includesInput: true }, { phase: 'accept', includesInput: true }],
      'Each valid Enter must dispatch the entered value exactly once')
    assert.deepEqual(unexpected, [], 'An unplanned mutation was blocked during form qualification')
    return { ref: check.ref, status: 'passed', boundary: 'controlled_skill_response' }
  } catch (error) {
    return { ref: check.ref, status: 'failed', boundary: 'controlled_skill_response', step,
      message: `${step}: ${String(error.message).split('\n')[0]}` }
  } finally {
    await page.unroute(pattern, intercept)
  }
}
