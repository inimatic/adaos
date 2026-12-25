import assert from 'node:assert/strict'
import { after, before, test } from 'node:test'
import { chromium } from 'playwright'
import { observeFormContract } from './form-contract-probe.mjs'

const origin = 'http://127.0.0.1:35991'
const check = { ref: 'modal:edit/widget:editor', widget_id: 'commands', command_id: 'edit',
  form_id: 'editor', field_id: 'name', target: 'fixture.save', close_on_success: true }
let browser

before(async () => {
  browser = await chromium.launch({ channel: process.env.ADAOS_BUILDER_BROWSER_CHANNEL || undefined })
})
after(async () => browser?.close())

async function observe({ width = 1280, behavior = 'close', closeOnSuccess = true }) {
  const page = await browser.newPage({ viewport: { width, height: 800 }, serviceWorkers: 'block' })
  let realWrites = 0
  try {
    await page.route(`${origin}/api/**`, route => {
      realWrites += 1
      return route.fulfill({ json: { ok: true, result: { ok: true } } })
    })
    await page.route(`${origin}/`, route => route.fulfill({ contentType: 'text/html', body: `
      <div data-webui-widget-id="commands"><button data-command-id="edit">Open</button></div>
      <ion-modal hidden>
        <div data-webui-widget-id="editor">
          <div class="form-widget">
            <label data-webui-field-id="name">Name <input required></label>
            <button type="button">Save</button>
          </div>
        </div>
      </ion-modal>
      <script>
        const opener = document.querySelector('[data-command-id="edit"]')
        const modal = document.querySelector('ion-modal')
        const editor = document.querySelector('[data-webui-widget-id="editor"]')
        const field = editor.querySelector('input')
        function close() {
          modal.hidden = true
          modal.classList.remove('show-modal')
          opener.focus()
        }
        opener.onclick = () => {
          modal.hidden = false
          modal.classList.add('show-modal')
          field.focus()
        }
        modal.onkeydown = async event => {
          if (event.key === 'Escape') close()
          if (event.key !== 'Enter' || event.target !== field) return
          editor.querySelector('.form-widget').dataset.invalid = String(!field.value)
          if (!field.value || ${JSON.stringify(behavior)} === 'ignore-enter') return
          const response = await fetch('/api/tools/call', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ tool: 'fixture:save', arguments: { name: field.value } }) })
          const { result } = await response.json()
          editor.dataset.webuiCommandState = result.ok ? 'completed' : 'failed'
          if (result.ok && ${JSON.stringify(behavior)} === 'close') close()
        }
      </script>` }))
    await page.goto(origin)
    const result = await observeFormContract(page, { ...check, close_on_success: closeOnSuccess }, {
      runtimeOrigin: origin, clientOrigin: origin, timeout: 1000,
    })
    assert.equal(realWrites, 0)
    return result
  } finally { await page.close() }
}

test('requires a bounded form journey in wide and compact viewports', async () => {
  for (const width of [1280, 390]) {
    assert.deepEqual(await observe({ width }), {
      ref: check.ref, status: 'passed', boundary: 'controlled_skill_response',
    })
  }
  assert.equal((await observe({ behavior: 'stay-open', closeOnSuccess: false })).status, 'passed')
})

test('fails an ignored Enter or a dialog left open after confirmed success', async () => {
  const ignored = await observe({ behavior: 'ignore-enter' })
  assert.equal(ignored.status, 'failed')
  assert.equal(ignored.step, 'retain the draft after refusal')
  const noClose = await observe({ behavior: 'stay-open' })
  assert.equal(noClose.status, 'failed')
  assert.equal(noClose.step, 'honor the accepted dismissal policy after success')
})
