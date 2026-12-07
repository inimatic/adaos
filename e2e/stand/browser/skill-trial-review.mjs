// Open a real messenger link with an existing owner session. An optional second
// argument opens an earlier review first to exercise restoration in the same profile.
import assert from 'node:assert/strict'
import { chromium, expect } from '@playwright/test'

assert(process.argv[2], 'Usage: node skill-trial-review.mjs <skill-Trial-link> [previous-review-link]')
const link = new URL(process.argv[2])
const previous = process.argv[3] ? new URL(process.argv[3]) : null
const noticeId = url => url.searchParams.get('trial_review_id')
assert(link.searchParams.get('intent') === 'webspace.open' && noticeId(link))
if (previous) {
  assert.equal(previous.origin, link.origin)
  assert(previous.searchParams.get('intent') === 'webspace.open' && noticeId(previous) && noticeId(previous) !== noticeId(link))
}

const token = process.env.ADAOS_E2E_HUB_TOKEN
const storageState = process.env.ADAOS_E2E_STORAGE_STATE
assert(token || storageState, 'Supply an owner storage state or a local test Hub token')
const api = new URL(process.env.ADAOS_E2E_API || 'http://127.0.0.1:8777')
const timeout = 120_000
if (token) {
  const loopback = hostname => ['localhost', '127.0.0.1', '[::1]'].includes(hostname)
  assert(loopback(link.hostname) && loopback(api.hostname), 'Use a loopback client and Hub with a local token')
  await expect.poll(async () => {
    try { return (await fetch(new URL('/health/ready', api), { signal: AbortSignal.timeout(5000) })).status }
    catch { return 0 }
  }, { timeout, intervals: [1000, 3000, 5000], message: 'The Hub must be ready to serve the owner review' }).toBe(200)
}

const browser = await chromium.launch({ channel: process.env.ADAOS_E2E_BROWSER_CHANNEL || undefined })
try {
  const context = await browser.newContext({ storageState })
  if (token) {
    const localHubUrl = new URL(api)
    localHubUrl.hostname = link.hostname
    await context.addInitScript(({ origin, base, localHubUrl, token, subnet, webspace, device }) => {
      if (location.origin !== origin) return
      window.__ADAOS_BASE__ = window.__ADAOS_FIXED_RUNTIME_BASE__ = base
      window.__ADAOS_TOKEN__ = token
      const local = {
        adaos_hub_base: base, adaos_local_hub_base: base, adaos_local_hub_url: localHubUrl,
        adaos_hub_token: token, adaos_local_hub_token: token, adaos_try_local_hub: '1',
        adaos_local_subnet_id: subnet, adaos_webspace_id: webspace,
        adaos_selected_zone: 'lo', adaos_last_used_zone: 'lo', adaos_env_type: 'dev',
      }
      if (device) local.adaos_device_id = device
      for (const [k, v] of Object.entries(local)) localStorage.setItem(k, v)
    }, { origin: link.origin, base: api.origin, localHubUrl: localHubUrl.origin, token, subnet: link.searchParams.get('subnet_id'),
      webspace: link.searchParams.get('webspace_id'), device: process.env.ADAOS_E2E_DEVICE_ID })
  }
  const verdictAttempts = []
  await context.route('**/api/component-updates/**', async route => {
    const request = route.request()
    if (request.method() === 'POST') {
      const path = new URL(request.url()).pathname
      if (!path.endsWith('/respond') || !['presented', 'review_started'].includes(request.postDataJSON()?.action)) {
        verdictAttempts.push(path)
        return route.abort()
      }
    }
    await route.continue()
  })

  if (token) {
    // Let the local Hub establish the owner session before following an external
    // link in a fresh tab, as an already signed-in messenger user would.
    const home = new URL(link.pathname, link.origin)
    home.searchParams.set('webspace_id', link.searchParams.get('webspace_id'))
    home.searchParams.set('scenario_id', link.searchParams.get('expected_scenario_id'))
    const signIn = await context.newPage()
    await signIn.goto(home.href, { waitUntil: 'domcontentloaded' })
    await expect(signIn.locator('.header-tools')).toBeVisible({ timeout })
    await signIn.close()
  }
  const page = await context.newPage()
  const detail = page.locator('.component-updates-panel .component-update-detail')
  const reviewReads = []
  const assetErrors = []
  page.on('requestfailed', req => {
    if (['document', 'script'].includes(req.resourceType())) {
      assetErrors.push({ path: new URL(req.url()).pathname, error: req.failure()?.errorText })
    }
  })
  page.on('response', r => {
    const path = new URL(r.url()).pathname
    if (r.status() >= 400 && ['document', 'script'].includes(r.request().resourceType())) {
      assetErrors.push({ path, status: r.status() })
    }
    if (path.includes('/component-updates/') && path.endsWith('/review')) {
      reviewReads.push({ path, status: r.status() })
    }
  })
  async function openReview(url, reload = false) {
    const id = noticeId(url)
    const path = '/api/component-updates/' + encodeURIComponent(id) + '/review'
    let response
    try {
      const [ownerRead] = await Promise.all([
        page.waitForResponse(r => r.request().method() === 'GET' && new URL(r.url()).pathname.endsWith(path), { timeout }),
        reload ? page.reload({ waitUntil: 'domcontentloaded' }) : page.goto(url.href, { waitUntil: 'domcontentloaded' }),
      ])
      response = ownerRead
    } catch (error) {
      const current = new URL(page.url())
      const shell = await page.evaluate(() => {
        const el = document.querySelector('app-root')
        const app = el && window.ng?.getComponent(el)
        const snapshot = app?.ydoc?.getMaterializationSnapshot?.()
        return { title: document.title, scripts: document.scripts.length, mounted: !!el?.children.length, authenticated: app?.isAuthenticated,
          rendered: snapshot?.currentScenario, ready: snapshot?.ready, zone: app?.currentZoneId }
      })
      throw new Error(`Review ${id} did not load at ${current.origin}. Current notice ${noticeId(current)}, `
        + `expected scenario ${current.searchParams.get('expected_scenario_id')}, visible cards ${await detail.count()}. `
        + JSON.stringify({ shell, reviewReads, assetErrors: assetErrors.slice(-5) }), { cause: error })
    }
    assert.equal(response.status(), 200)
    const result = await response.json()
    const identity = result.review || result.outcome
    assert.equal(identity?.notice_id, id)
    assert.equal(result.notice?.notice_id, id)
    await expect(detail.locator('header small')).toContainText(result.notice.component.id, { timeout })
    await expect(detail.locator('header small')).toContainText(identity.version, { timeout })
    assert.equal(noticeId(new URL(page.url())), id)
    return result
  }

  if (previous) await openReview(previous)
  const checks = []
  for (const reload of [false, true]) {
    const { review, outcome } = await openReview(link, reload)
    const identity = review || outcome
    assert.equal(identity.presentation?.kind, 'skill_modal', 'Supply a review link for a skill dialog')
    const { presentation, target, candidate_ref: candidate } = identity
    const state = review ? 'active' : outcome.state
    if (process.env.ADAOS_E2E_REVIEW_STATE) assert.equal(state, process.env.ADAOS_E2E_REVIEW_STATE)
    const check = { navigation: reload ? 'reload' : 'link', notice: identity.notice_id, candidate: candidate.candidate_id,
      version: identity.version, modal: presentation.modal_id, state }
    const accept = detail.locator('footer').getByRole('button', { name: /^(accept|принять)/i })
    if (outcome) {
      await expect(accept).toHaveCount(0, { timeout })
      await expect(detail.locator('.component-update-state')).toBeVisible({ timeout })
      assert.equal(new URL(page.url()).searchParams.get('expected_scenario_id'), target.scenario_id)
      checks.push({ ...check, decision_available: false })
      continue
    }
    const expected = { candidate_id: candidate.candidate_id, release_digest: candidate.release_digest,
      package_digest: candidate.package_digest, application_id: review.application_id,
      webspace_id: target.webspace_id, source: 'local_trial' }
    if (target.node_id) expected.node_id = target.node_id

    await expect.poll(() => page.locator('ion-modal.show-modal ada-schema-modal').evaluateAll(elements =>
      elements.filter(el => el.getClientRects().length).map(el => {
        const schema = el.closest('ion-modal')?.componentProps?.schema || window.ng?.getComponent(el)?.schema
        return { id: schema?.id, component: schema?._adaos?.component, receipt: schema?._adaos?.reviewCandidate }
      })), { timeout }).toContainEqual(expect.objectContaining({
      id: presentation.modal_id, component: presentation.component, receipt: expect.objectContaining(expected),
    }))
    await expect(accept).toBeEnabled({ timeout })
    assert.equal(new URL(page.url()).searchParams.get('expected_scenario_id'), target.scenario_id)
    checks.push({ ...check, decision_available: true, exact_dialog_visible: true })
  }
  assert.deepEqual(verdictAttempts, [], 'Opening a review must not submit an owner decision')
  console.log(JSON.stringify({ previous: previous && noticeId(previous), checks, owner_verdicts: 0 }))
} finally {
  await browser.close()
}
