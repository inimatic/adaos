// Independent screenshot witness for the production Client widgets exercised
// by composable-workspaces.spec.ts. Run Karma on an isolated port with
// client.args=['--activity-capture'], browsers:[], then invoke this script.
// No installed application, owner data, or external service is used.
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createHash } from 'node:crypto'
import { chromium } from './node_modules/playwright/index.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const root = path.resolve(here, '../../..')
const output = path.resolve(process.env.ADAOS_ACTIVITY_OUTPUT ||
  path.join(root, 'e2e', 'artifacts', 'activity-experience', new Date().toISOString().replace(/[:.]/g, '-')))
const runner = process.env.ADAOS_ACTIVITY_KARMA_URL || 'http://127.0.0.1:9884/'
const expected = ['builder-prototype-wide', 'builder-idea-wide', 'pm-focus-wide', 'builder-prototype-390', 'builder-prototype-320']
fs.mkdirSync(output, {recursive:true})

const browser = await chromium.launch({headless:true})
const context = await browser.newContext({viewport:{width:1600,height:1100}, deviceScaleFactor:1})
const page = await context.newPage()
const errors = []
page.on('pageerror', error=>errors.push(String(error)))
const captures = []
try {
  const deadline = Date.now() + 180_000
  while (true) {
    try {
      const response = await page.goto(runner,{waitUntil:'domcontentloaded',timeout:5000})
      if (response?.ok()) break
    } catch {}
    if (Date.now()>deadline) throw Error('Isolated Karma runner did not become ready')
    await page.waitForTimeout(500)
  }
  while(captures.length<expected.length) {
    if(Date.now()>deadline + 120_000) throw Error('Timed out waiting for activity specimens: ' + expected.filter(name=>!captures.some(row=>row.name===name)))
    let seen = false
    for(const frame of page.frames()) {
      const target=frame.locator('[data-activity-capture]').first()
      if(!await target.count()) continue
      const name=await target.getAttribute('data-activity-capture')
      if(!expected.includes(name)||captures.some(row=>row.name===name)) continue
      await target.scrollIntoViewIfNeeded()
      const geometry=await target.evaluate(shell=>{
        const rect=shell.getBoundingClientRect()
        return {
          width:Math.round(rect.width), height:Math.round(rect.height),
          pageOverflow:shell.scrollWidth-shell.clientWidth,
          regions:[...shell.querySelectorAll('[data-region-id]')].filter(node=>!node.hidden&&node.getBoundingClientRect().height>0)
            .map(node=>{ const r=node.getBoundingClientRect();return {id:node.getAttribute('data-region-id'),x:Math.round(r.left-rect.left),y:Math.round(r.top-rect.top),width:Math.round(r.width),height:Math.round(r.height)} }),
          current:[...shell.querySelectorAll('.step-item[aria-current=step]')].map(node=>node.getAttribute('data-focus-ref')),
          inspected:[...shell.querySelectorAll('.step-item[aria-pressed=true]')].map(node=>node.getAttribute('data-focus-ref')),
          headings:[...shell.querySelectorAll('[role=heading]')].filter(node=>node.getBoundingClientRect().height>0).map(node=>node.textContent.trim()),
          failures:[...shell.querySelectorAll('[data-webui-render-state=error],[data-webui-render-state=unsupported],[data-webui-render-state=loading]')]
            .map(node=>node.getAttribute('data-webui-widget-id')),
        }
      })
      const file=path.join(output,name+'.png')
      const bytes=await target.screenshot({path:file,animations:'disabled'})
      captures.push({name,file:path.basename(file),sha256:'sha256:'+createHash('sha256').update(bytes).digest('hex'),...geometry})
      await target.evaluate((node,name)=>node.setAttribute('data-activity-captured',name),name)
      console.log(name,geometry)
      seen=true
    }
    if(!seen) await page.waitForTimeout(80)
  }
  // The last spec is acknowledged only after its independent capture.
  await page.waitForTimeout(1000)
  const receipt={schema:'adaos.e2e.activity_experience_browser.v1',fixture:true,real_human_acceptance:false,
    captures,errors,ok:captures.length===expected.length&&captures.every(row=>row.pageOverflow<=2&&!row.failures.length)&&!errors.length}
  fs.writeFileSync(path.join(output,'browser-receipt.json'),JSON.stringify(receipt,null,2)+'\n')
  if(!receipt.ok) process.exitCode=1
} finally { await browser.close() }
