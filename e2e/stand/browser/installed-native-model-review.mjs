import assert from 'node:assert/strict'
import path from 'node:path'

const scenario='cw_native_pm'
const route='/fixture/installed-native-model-review'

export async function installedNativeModelReview({api,openPage,snapshot,output,checks}) {
  const command=await api(`${route}/parameters`)
  const read=()=>api(route)
  const proof=await api('/fixture/native-activity-proof')
  async function submit(payload) {
    const response=await api('/api/tools/call','POST',payload)
    return response.result??response
  }
  async function waitFor(test, label) {
    for(let i=0;i<100;i++){
      const state=await read()
      assert.equal(state.new_inference_calls,0)
      assert.ok(state.retained_provider_replays<=1)
      const match=test(state)
      if(match)return {state,match}
      await new Promise(resolve=>setTimeout(resolve,500))
    }
    assert.fail(label)
  }
  const initial=await read()
  assert.equal(initial.revision,'001');assert.equal(initial.decisions.length,0)
  assert.equal(initial.retained_provider_replays,0)
  const en={lang:'en',theme:'light'},ru={lang:'ru',theme:'dark'}
  const wide=await openPage(1440,960,en)
  await wide.page.locator('[data-webui-widget-id="design-preview-inline"] [data-preview-status="ready"]').waitFor({timeout:75000})
  const staleKey=command.request_id+'-stale'
  const stale=await submit({...command,request_id:staleKey,idempotency_key:staleKey,
    arguments:{...command.arguments,expected_publication_ref:'prototype-publication:'+'0'.repeat(24)}})
  assert.equal(stale.status,'native_semantic_review_requires_selection',JSON.stringify(stale))
  assert.equal(stale.model_calls,0)
  assert.deepEqual(await read(),initial)
  const offered=await submit(command)
  assert.equal(offered.status,'semantic_model_review_presented',JSON.stringify(offered))
  assert.equal(offered.option_set.review_mode,'model_proposal')
  assert.equal(offered.option_set.options.length,1)
  assert.ok(!offered.semantic_transaction&&!offered.semantic_request)
  const retry=await submit(command)
  assert.equal(retry.interaction_id,offered.interaction_id,JSON.stringify(retry))
  const pending=await waitFor(state=>state.decisions.find(row=>row.interaction_id===offered.interaction_id&&!row.dispatch),
    'Installed Builder must retain one decision and no application write')
  assert.equal(pending.state.retained_provider_replays,1)
  assert.equal(pending.state.publication_ref,initial.publication_ref)
  assert.equal(pending.state.generation,initial.generation)
  assert.equal(pending.state.same_change_requirements,true)
  assert.equal(pending.match.source.kind,'verified_tool_invocation')
  assert.equal(pending.match.source.request_id,command.request_id)
  assert.notEqual(pending.match.source.job_id,pending.match.source.retained_provenance.followup_job,
    'The isolated AI owner opens its own job; only retained response bytes are reused')
  const [option]=pending.match.review.alternatives
  assert.equal(option.choice_id,offered.option_set.options[0].option_id)
  assert.equal(option.candidate_digest,initial.independently_expected.semantic_digest)
  assert.equal(option.facts.length,3)
  const expected={
    'fixture.initial_selection_ref':['builder','site-studio'],
    'title.en':['Conference interpretation service','Conference interpreting · first-user demo'],
    'title.ru':['Сервис устного перевода конференций','Синхронный перевод · демонстрация для первого пользователя'],
  }
  async function show(witness, locale) {
    const {page}=witness
    const trigger=page.locator('ion-button.pending-actions-trigger')
    await trigger.waitFor({timeout:20000})
    if(await trigger.getAttribute('aria-expanded')!=='true')await trigger.click({timeout:15000})
    const panel=page.locator('.pending-actions-panel:visible').last()
    const choice=panel.locator(`[data-review-choice="${option.choice_id}"]`)
    await choice.waitFor({timeout:25000})
    for(const fact of option.facts){
      const delta=choice.locator(`[data-review-property="${fact.property}"]`)
      const [before,after]=expected[fact.property]
      assert.equal(fact.before,before);assert.equal(fact.after,after)
      assert.equal(await delta.locator('.before dt').innerText(),locale==='ru'?'До':'Before')
      assert.equal(await delta.locator('.after dt').innerText(),locale==='ru'?'После':'After')
      assert.equal(await delta.locator('.before dd').innerText(),before)
      assert.equal(await delta.locator('.after dd').innerText(),after)
    }
    const metrics=await choice.locator('dd').evaluateAll(nodes=>nodes.map(el=>[el.clientWidth,el.scrollWidth]))
    assert.ok(metrics.length===6&&metrics.every(([width,scroll])=>width>0&&scroll<=width+1))
    assert.equal((await read()).publication_ref,initial.publication_ref)
    await page.screenshot({path:path.join(output,`installed-model-review-${locale}.png`),animations:'disabled'})
    return panel.locator('.pending-action-item').filter({has:page.locator(`[data-review-choice="${option.choice_id}"]`)})
  }
  await show(wide,'en');await wide.context.close()
  const compact=await openPage(390,844,ru)
  const choice=await show(compact,'ru')
  checks.push({check:'installed_builder_retains_one_model_review_with_exact_facts_no_early_effect',
    source:pending.match.source,typedEffects:option.facts,exactBase:initial.publication_ref,stalePrevented:true,duplicatePrevented:true,
    widths:[1440,390],newInference:0})
  await choice.getByRole('button',{name:/Apply change|Применить изменение/}).press('Enter',{timeout:15000})
  const adopted=await waitFor(state=>state.decisions.find(row=>row.interaction_id===offered.interaction_id&&row.dispatch?.status==='succeeded'),
    'An actual browser choice must apply the verified model proposal exactly once')
  const next=adopted.state,dispatch=adopted.match.dispatch
  assert.equal(next.revision,'002');assert.equal(next.generation,initial.generation+1)
  assert.deepEqual(next.lineage,[next.publication_ref,initial.publication_ref])
  assert.equal(next.publication_ref,next.independently_expected.publication_ref)
  assert.equal(next.semantic_digest,next.independently_expected.semantic_digest)
  assert.equal(next.artifact_digest,next.independently_expected.renderer_digest)
  assert.equal(next.same_source_tree,true);assert.equal(next.same_runtime_records,true)
  assert.equal(next.same_brief_and_scope,true);assert.equal(next.same_change_requirements,true)
  assert.equal(next.same_delivery,true);assert.equal(next.automation_status,initial.automation_status)
  assert.equal(next.stable,initial.stable)
  assert.equal(dispatch.attempt_count,1);assert.equal(dispatch.outcome.model_calls,0)
  assert.equal(dispatch.actor_id,'user:cw-preview-owner')
  await compact.context.close()
  checks.push({check:'canonical_browser_choice_adopts_the_independent_exact_successor_once',
    publication:next.publication_ref,semantic:next.semantic_digest,renderer:next.artifact_digest,dispatch,
    kept:['runtime records','Brief','source scope','working files','requirements','release state']})
  const renders=[]
  for(const [width,height,locale] of [[1440,960,en],[390,844,ru]]){
    const {page,context}=await openPage(width,height,locale)
    const launch=page.locator('[data-webui-widget-id="design-preview-commands"] [data-command-id="open"]')
    await launch.waitFor({timeout:60000})
    const [result]=await Promise.all([context.waitForEvent('page',{timeout:65000}),launch.click({timeout:15000})])
    const resultPeer=result.locator('[data-region-peer="result"]')
    const heading='activity-'+proof.activity_id+(proof.copy_witness.moment_ref?'-'+proof.copy_witness.moment_ref+'-heading':'-goal')
    const title=result.locator(`[data-webui-widget-id="${heading}"]`)
    await title.waitFor({state:'attached',timeout:45000})
    if(!await title.isVisible()&&await resultPeer.isVisible())await resultPeer.click()
    const caption=expected['title.'+locale.lang][1]
    const materialized=await snapshot(result)
    assert.equal(materialized.revision,next.revision,`The installed Open Preview action must follow the committed head: ${await title.textContent()}`)
    // The title is a data parameter in a localized heading template; the
    // complete rendered heading is intentionally not just the raw value.
    await title.getByText(caption,{exact:false}).first().waitFor({timeout:45000})
    const selected=Object.values(proof.records).find(row=>row.id===expected['fixture.initial_selection_ref'][1])
    await result.locator(`[data-webui-widget-id="${proof.inspection}-inspection"]`)
      .getByText(selected.evidence[locale.lang],{exact:true}).waitFor({timeout:25000})
    const rendered=await snapshot(result)
    assert.equal(rendered.scenario,scenario);assert.equal(rendered.revision,next.revision)
    renders.push({lang:locale.lang,width,caption,fingerprint:rendered.fingerprint,selected:selected.id})
    await result.screenshot({path:path.join(output,`installed-model-review-current-${locale.lang}.png`),animations:'disabled'})
    await context.close()
  }
  assert.equal(renders[0].fingerprint,renders[1].fingerprint)
  assert.equal((await read()).retained_provider_replays,1)
  checks.push({check:'installed_preview_reopens_exact_model_successor_in_both_languages',renders,additionalProviderAttempts:0})
}
