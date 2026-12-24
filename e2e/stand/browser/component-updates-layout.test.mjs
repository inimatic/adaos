import assert from 'node:assert/strict'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { chromium } from '@playwright/test'
import sass from '../../../src/adaos/integrations/adaos-client/node_modules/sass/sass.node.js'

const stylesheet = new URL('../../../src/adaos/integrations/adaos-client/src/app/app.component.scss', import.meta.url)
const css = sass.compile(fileURLToPath(stylesheet)).css

test('the changes list scrolls within the journal with and without a status message', async () => {
  const browser = await chromium.launch()
  try {
    for (const width of [390, 1280]) {
      const page = await browser.newPage({ viewport: { width, height: 720 } })
      for (const status of ['', '<p class="component-updates-message">Review saved</p>']) {
        await page.setContent(`<style>* { box-sizing: border-box } ${css}</style>
          <section class="component-updates-panel">
            <header class="component-updates-panel__header">Latest changes <label><input type="checkbox"> Show all</label></header>
            ${status}
            <div class="component-updates-body">
              <nav class="component-updates-list">${Array.from({ length: 60 }, (_, i) =>
                `<button><strong>Application ${i}</strong><small>Waiting for review</small></button>`).join('')}</nav>
              <article class="component-update-detail">Review details</article>
            </div>
          </section>`)
        const layout = await page.locator('.component-updates-list').evaluate(list => {
          list.scrollTop = list.scrollHeight
          const panel = list.closest('.component-updates-panel').getBoundingClientRect()
          return {
            scrolled: list.scrollTop > 0,
            lastVisible: list.lastElementChild.getBoundingClientRect().bottom <= list.getBoundingClientRect().bottom + 1,
            insidePanel: list.getBoundingClientRect().bottom <= panel.bottom && panel.bottom <= innerHeight,
          }
        })
        assert.deepEqual(layout, { scrolled: true, lastVisible: true, insidePanel: true })
      }
      await page.close()
    }
  } finally { await browser.close() }
})
