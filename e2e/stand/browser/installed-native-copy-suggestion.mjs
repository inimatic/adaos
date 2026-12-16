import assert from 'node:assert/strict'
import path from 'node:path'

const scenario='cw_native_independent_directories'
const source='Предложи короткое название для вида Instruments на английском'
const unknown='Предложи короткое название для вида «Неизвестный вид» на английском'
const proposed='Instrument inventory'
const authorWording='Equipment at both locations'
const refinement='Уточнение: '+authorWording

export async function installedNativeCopySuggestion({api,openPage,snapshot,output,checks,checkRefinement=false}) {
  const read=()=>api('/fixture/installed-native-evolution')
  const original=await read()
  assert.equal(original.revision,'001');assert.equal(original.decisions.length,0)
  const en={lang:'en',theme:'light'},ru={lang:'ru',theme:'dark'}
  const initial=await openPage(1440,960,ru)
  const toolbar='[data-webui-widget-id="design-preview-commands"]'
  const chat='[data-webui-widget-id="design-conversation-side-task"]'
  const area=initial.page.locator(`${chat} textarea`)
  await initial.page.locator('[data-webui-widget-id="design-preview-inline"] [data-preview-status="ready"]').waitFor({timeout:75000})
  async function observe(test, stop) {
    for(let i=0;i<100;i++){
      const state=await read()
      assert.equal(state.real_inference_calls,0)
      assert.equal(state.provider_attempts,0,'Must not invoke generic fallback')
      const match=test(state)
      if(match)return {state,match}
      await new Promise(resolve=>setTimeout(resolve,500))
    }
    assert.fail(stop)
  }
  await area.fill(unknown,{timeout:20000});await area.press('Enter')
  await initial.page.locator(chat).getByText(/Такой надписи нет в текущем прототипе/i).waitFor({timeout:40000})
  assert.deepEqual(await read(),original)
  await area.fill(source,{timeout:20000});await area.press('Enter')
  const pending=await observe(state=>state.decisions.find(row=>row.source.text===source && !row.dispatch),
    'Ordinary typed chat should produce exactly one scoped model suggestion')
  assert.equal(pending.match.source.role,'user')
  assert.equal(pending.match.source.thread_id,'prompt-project:scenario:'+scenario)
  assert.equal(pending.state.publication_ref,original.publication_ref)
  assert.equal(pending.state.synthetic_provider_requests,1)
  assert.equal(pending.state.synthetic_provider_attempts,1)
  assert.deepEqual(pending.state.admitted_properties,[{write_masks:[{ref:'view:instruments_catalog',properties:['title.en']}],
    max_ops:1,operation_kinds:['label.set']}])
  await initial.context.close()
  const compact=await openPage(390,844,ru)
  async function openPending(){
    const trigger=compact.page.locator('ion-button.pending-actions-trigger')
    await trigger.waitFor({timeout:20000})
    if(await trigger.getAttribute('aria-expanded')!=='true')await trigger.click({timeout:15000})
    return compact.page.locator('.pending-actions-panel:visible').last()
  }
  const panel=await openPending()
  assert.equal(pending.match.review.alternatives.length,1)
  const [option]=pending.match.review.alternatives
  const exact=panel.locator(`[data-review-choice="${option.choice_id}"] [data-review-property="title.en"]`)
  await exact.waitFor({timeout:20000})
  assert.equal(await exact.locator('.before dd').innerText(),'Instruments')
  assert.equal(await exact.locator('.after dd').innerText(),proposed)
  assert.equal(await exact.locator('.before dt').innerText(),'До')
  assert.equal(await exact.locator('.after dt').innerText(),'После')
  assert.equal((await read()).generation,original.generation)
  await compact.page.screenshot({path:path.join(output,'ordinary-model-suggestion-review.png'),animations:'disabled'})
  checks.push({check:'ordinary_verified_turn_discovers_only_one_writable_localized_property',source:pending.match.source,
    typedEffect:option.facts[0],sentRealInference:false,unknownLabelClarifiedWithoutRequest:true})
  let choice=pending.match, approved=proposed
  if(checkRefinement){
    await panel.getByText(/Хотите предложить свой текст?/i).first().waitFor({timeout:15000})
    await panel.getByRole('button',{name:/Уточнить запрос/i}).press('Enter',{timeout:15000})
    const refused=await observe(state=>state.decisions.find(row=>row.interaction_id===pending.match.interaction_id && row.dispatch?.status==='cancelled'),
      'Refine must close the original choice without applying it')
    assert.equal(refused.state.publication_ref,original.publication_ref)
    assert.equal(refused.state.generation,original.generation)
    assert.equal(refused.match.dispatch.outcome.reason_code,'semantic_option_refinement_requested')
    const topic=await openPage(1440,960,ru)
    const composer=topic.page.locator(`${chat} textarea`)
    await composer.fill(refinement,{timeout:25000});await composer.press('Enter')
    const followup=await observe(state=>state.decisions.find(row=>row.source.text===refinement && !row.dispatch),
      'The ordinary chat must propose the exact replacement only after Refine')
    assert.equal(followup.match.source.thread_id,pending.match.source.thread_id)
    assert.equal(followup.state.publication_ref,original.publication_ref)
    assert.equal(followup.state.generation,original.generation)
    assert.equal(followup.state.synthetic_provider_requests,1)
    assert.equal(followup.state.synthetic_provider_attempts,1)
    assert.equal(followup.state.decisions.length,2)
    assert.deepEqual(followup.match.review.source,pending.match.review.source)
    const [replacement]=followup.match.review.alternatives
    assert.deepEqual(replacement.facts,[{...option.facts[0],after:authorWording}])
    await composer.fill('Уточнение: A second independent attempt',{timeout:20000});await composer.press('Enter')
    await topic.page.locator(chat).getByText(/Вы уже предложили новый текст/i).waitFor({timeout:40000})
    assert.equal((await read()).decisions.length,2)
    await topic.context.close()
    const nextPanel=await openPending()
    const exactReplacement=nextPanel.locator(`[data-review-choice="${replacement.choice_id}"] [data-review-property="title.en"]`)
    await exactReplacement.waitFor({timeout:20000})
    assert.equal(await exactReplacement.locator('.before dd').innerText(),'Instruments')
    assert.equal(await exactReplacement.locator('.after dd').innerText(),authorWording)
    await compact.page.screenshot({path:path.join(output,'human-refinement-review.png'),animations:'disabled'})
    choice=followup.match
    approved=authorWording
    checks.push({check:'ordinary_refinement_reuses_one_exact_slot_without_restarting_the_task',originalRefused:refused.match.source,
      newHumanTurn:choice.source,typedEffect:replacement.facts[0],sameBase:true,duplicateReplyRefused:true,newModelRequests:0})
  }
  await (await openPending()).getByRole('button',{name:'Применить изменение'}).press('Enter',{timeout:15000})
  const accepted=await observe(state=>state.decisions.find(row=>row.interaction_id===choice.interaction_id && row.dispatch?.status==='succeeded'),
    'An actual human decision must commit the selected copy and nothing else')
  const next=accepted.state
  assert.equal(next.revision,'002');assert.equal(next.generation,original.generation+1)
  assert.deepEqual(next.lineage,[next.publication_ref,original.publication_ref])
  assert.equal(next.same_source_tree,true);assert.equal(next.same_runtime_records,true);assert.equal(next.same_brief_and_scope,true)
  assert.equal(next.same_change_requirements,true);assert.equal(next.same_delivery,true)
  assert.equal(next.change_status,'in_progress')
  assert.deepEqual(next.locale_titles,{...original.locale_titles,instruments_catalog:{...original.locale_titles.instruments_catalog,en:approved}})
  assert.equal(accepted.match.dispatch.actor_id,'user:cw-preview-owner')
  assert.equal(accepted.match.dispatch.attempt_count,1)
  assert.equal(next.synthetic_provider_requests,1)
  assert.equal(next.synthetic_provider_attempts,1)
  await compact.context.close()
  checks.push({check:'ordinary_copy_suggestion_commits_only_after_keyboard_confirmation',effect:accepted.match.dispatch.outcome,
    sourceAndRecordsPreserved:true,originalStillRetained:true})
  const rendered=[]
  for(const [width,height,locale] of [[1440,960,en],[390,844,ru]]){
    const witness=await openPage(width,height,locale)
    const launch=witness.page.locator(`${toolbar} [data-command-id="open"]`)
    await launch.waitFor({timeout:60000})
    const [result]=await Promise.all([witness.context.waitForEvent('page',{timeout:65000}),launch.click({timeout:15000})])
    const current=result.locator('[data-webui-widget-id="instruments_catalog"]')
    const caption=next.locale_titles.instruments_catalog[locale.lang]
    await current.getByText(caption,{exact:true}).first().waitFor({timeout:45000})
    await current.locator('[data-record-id="I1"]').waitFor({timeout:25000})
    const materialized=await snapshot(result)
    assert.equal(materialized.scenario,scenario);assert.equal(materialized.revision,next.revision)
    rendered.push({lang:locale.lang,width,caption,fingerprint:materialized.fingerprint})
    await result.screenshot({path:path.join(output,`ordinary-model-suggestion-applied-${locale.lang}.png`),animations:'disabled'})
    await witness.context.close()
  }
  assert.equal(rendered[0].fingerprint,rendered[1].fingerprint)
  checks.push({check:'ordinary_model_copy_update_observed_in_exact_standalone_preview',rendered,realInferenceCalls:0})
}
