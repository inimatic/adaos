import assert from 'node:assert/strict'
import {readFile} from 'node:fs/promises'
import path from 'node:path'

const scenario='cw_native_pm'
const focal='activity-independent_result_review-review-focal'
const oldOrder=['group:executor_inspection','group:parallel_observations']
const newOrder=oldOrder.toReversed()
const direction='Перемести панель «Независимые наблюдения» перед «Обзор исполнителей» в «Обзор независимых результатов» на русском'
const suggestion='Предложи порядок основных панелей в «Обзор независимых результатов»: сначала покажи независимые наблюдения.'
const refinement='Уточнение порядка: «Независимые наблюдения» перед «Обзор исполнителей»'
const originalOrderReply='Уточнение порядка: «Обзор исполнителей» перед «Независимые наблюдения»'
const names={
  en:['Executor review','Independent observations'],
  ru:['Обзор исполнителей','Независимые наблюдения'],
}

export async function installedNativeActivityOrder({api,openPage,snapshot,output,checks,checkSuggestion=false,checkRefinement=false}) {
  assert.ok(!checkRefinement||checkSuggestion)
  const request=checkSuggestion?suggestion:direction
  const unknown=checkSuggestion?suggestion.replace('Обзор независимых результатов','Несуществующий экран'):
    direction.replace('Независимые наблюдения','Неизвестная панель')
  const read=()=>api('/fixture/installed-native-evolution')
  const original=await read()
  assert.equal(original.revision,'001');assert.equal(original.decisions.length,0)
  assert.deepEqual(original.ordered_panels,oldOrder)
  const en={lang:'en',theme:'light'},ru={lang:'ru',theme:'dark'}
  const toolbar='[data-webui-widget-id="design-preview-commands"]'
  const chat='[data-webui-widget-id="design-conversation-side-task"]'
  const initial=await openPage(1440,960,ru)
  const composer=initial.page.locator(`${chat} textarea`)
  await initial.page.locator('[data-webui-widget-id="design-preview-inline"] [data-preview-status="ready"]').waitFor({timeout:75000})
  const observe=async(predicate,message)=>{
    for(let i=0;i<120;i++){
      const state=await read()
      assert.equal(state.model_requests,0)
      if(checkSuggestion)assert.equal(state.real_model_requests,0)
      const matched=predicate(state)
      if(matched)return {state,matched}
      await new Promise(resolve=>setTimeout(resolve,500))
    }
    assert.fail(message)
  }
  await composer.fill(unknown,{timeout:20000});await composer.press('Enter')
  const unknownGuidance=checkSuggestion?/Укажите название экрана и группу/i:/Укажите две панели из одной части экрана/i
  await initial.page.locator(chat).getByText(unknownGuidance).waitFor({timeout:40000})
  assert.deepEqual(await read(),original)
  await composer.fill(request,{timeout:20000});await composer.press('Enter')
  const proposed=await observe(state=>state.decisions.find(row=>row.source.text===request&&!row.dispatch),
    'The ordinary chat must produce one exact same-role order proposal')
  assert.equal(proposed.state.publication_ref,original.publication_ref)
  assert.equal(proposed.state.brief_digest,original.brief_digest)
  assert.equal(proposed.matched.source.thread_id,'prompt-project:scenario:'+scenario)
  if(checkSuggestion){
    assert.equal(proposed.state.synthetic_provider_attempts,1)
    assert.deepEqual(proposed.state.admitted_model_requests,[{write_masks:[{ref:'moment:review',properties:['focal_refs']}],
      max_ops:1,operation_kinds:['activity.moment.members.reorder']}])
  }
  let [option]=proposed.matched.review.alternatives
  assert.deepEqual(option.facts,[{kind:'presentation_order',subject_ref:'moment:review',property:'focal_refs',
    before:oldOrder,after:newOrder,captions:Object.fromEntries(['en','ru'].map(lang=>
      [lang,Object.fromEntries(oldOrder.map((ref,i)=>[ref,names[lang][i]]))]))}])
  await initial.context.close()
  async function reviewAt(width,height,prefs,screen='presentation-order-review'){
    const witness=await openPage(width,height,prefs)
    const trigger=witness.page.locator('ion-button.pending-actions-trigger')
    await trigger.waitFor({timeout:20000})
    if(await trigger.getAttribute('aria-expanded')!=='true')await trigger.click({timeout:15000})
    const panel=witness.page.locator('.pending-actions-panel:visible').last()
    // The fallback remains readable on a renderer that has not learned this
    // additive fact. The new shared renderer additionally shows the exact typed order.
    await panel.getByText(/Изменится только порядок панелей/i).first().waitFor({timeout:15000})
    const difference=panel.locator(`[data-review-choice="${option.choice_id}"] [data-review-property="focal_refs"]`)
    await difference.waitFor({timeout:20000})
    const expected=names[prefs.lang]
    assert.equal(await difference.locator('.before dd').innerText(),expected.join(' → '))
    assert.equal(await difference.locator('.after dd').innerText(),expected.toReversed().join(' → '))
    assert.equal(await difference.locator('.fact-label').innerText(),prefs.lang==='ru'?'Порядок панелей':'Panel order')
    assert.equal((await read()).publication_ref,original.publication_ref)
    await witness.page.screenshot({path:path.join(output,`${screen}-${prefs.lang}.png`),animations:'disabled'})
    return {...witness,panel}
  }
  const wide=await reviewAt(1440,960,en);await wide.context.close()
  let compact=await reviewAt(390,844,ru)
  checks.push({check:checkSuggestion?'ordinary_model_proposes_only_one_existing_panel_role_before_human_review':
    'ordinary_named_panel_order_is_exact_reviewed_copy_not_owner_precedence',effect:option.facts[0],
    languageAndWidth:[['en',1440],['ru',390]],realModelRequests:0,
    admittedSyntheticRequests:checkSuggestion?1:0,unknownNameNoEffect:true})
  let decision=proposed.matched
  if(checkRefinement){
    await compact.panel.getByText(/Хотите другой порядок/i).first().waitFor({timeout:15000})
    await compact.panel.getByRole('button',{name:/Уточнить запрос/i}).press('Enter',{timeout:15000})
    const declined=await observe(state=>state.decisions.find(row=>
      row.interaction_id===decision.interaction_id&&row.dispatch?.status==='cancelled'),
    'Refine must close the original model proposal without a publication')
    assert.equal(declined.matched.dispatch.outcome.reason_code,'semantic_option_refinement_requested')
    assert.equal(declined.state.publication_ref,original.publication_ref)
    assert.equal(declined.state.generation,original.generation)
    await compact.context.close()
    const topic=await openPage(1440,960,ru)
    const message=topic.page.locator(`${chat} textarea`)
    await message.fill(originalOrderReply,{timeout:25000});await message.press('Enter')
    await topic.page.locator(chat).getByText(/В текущем прототипе уже так/i).waitFor({timeout:40000})
    const noChange=await read()
    assert.equal(noChange.decisions.length,1);assert.equal(noChange.publication_ref,original.publication_ref)
    await message.fill(refinement,{timeout:25000});await message.press('Enter')
    const followup=await observe(state=>state.decisions.find(row=>row.source.text===refinement&&!row.dispatch),
      'The original chat must produce one new review from the exact authored order')
    assert.notEqual(followup.matched.interaction_id,decision.interaction_id)
    assert.equal(followup.state.publication_ref,original.publication_ref)
    assert.equal(followup.state.generation,original.generation)
    assert.equal(followup.state.synthetic_provider_attempts,1)
    assert.deepEqual(followup.matched.review.source,decision.review.source)
    const [replacement]=followup.matched.review.alternatives
    // The retained real PM has only two primary members. The opposite
    // permutation is the current state (the no-op above); the author may
    // independently request the same change under a *new* decision.
    assert.deepEqual(replacement.facts,option.facts)
    assert.notEqual(replacement.effect_digest,option.effect_digest)
    await message.fill(refinement+' на русском',{timeout:20000});await message.press('Enter')
    await topic.page.locator(chat).getByText(/Вы уже предложили другой порядок/i).waitFor({timeout:40000})
    assert.equal((await read()).decisions.length,2)
    await topic.context.close()
    option=replacement
    decision=followup.matched
    compact=await reviewAt(390,844,ru,'presentation-order-refinement')
    checks.push({check:'ordinary_order_refinement_reuses_one_existing_role_and_requires_its_own_choice',
      originalRefused:declined.matched.source,newHumanTurn:decision.source,typedEffect:replacement.facts[0],
      currentArrangementNoop:true,duplicateReplyRefused:true,newModelRequests:0})
  }
  await compact.panel.getByRole('button',{name:'Применить изменение'}).press('Enter',{timeout:15000})
  const applied=await observe(state=>state.decisions.find(row=>row.interaction_id===decision.interaction_id&&row.dispatch?.status==='succeeded'),
    'The browser decision must commit the selected authored arrangement')
  const current=applied.state
  assert.equal(current.revision,'002');assert.equal(current.generation,original.generation+1)
  assert.deepEqual(current.lineage,[current.publication_ref,original.publication_ref])
  assert.deepEqual(current.ordered_panels,newOrder)
  assert.notEqual(current.brief_ref,original.brief_ref)
  assert.equal(current.original_brief_ref,original.brief_ref)
  for(const key of ['same_business_brief','same_change_requirements','same_source_scope','same_runtime_records',
    'same_source_tree','unchanged_outside_order','same_delivery'])assert.equal(current[key],true,key)
  assert.equal(current.inspection.status,'verified');assert.equal(current.inspection.write_count,1)
  assert.equal(current.inspection.design_revision.previous_brief_ref,original.brief_ref)
  assert.equal(current.inspection.design_revision.brief_ref,current.brief_ref)
  assert.equal(current.inspection.design_revision.decision.option_id,option.choice_id)
  assert.equal(applied.matched.dispatch.actor_id,'user:cw-preview-owner')
  assert.equal(applied.matched.dispatch.attempt_count,1)
  await compact.context.close()
  let exactIndependentEffect
  if(checkSuggestion){
    assert.equal(current.synthetic_provider_attempts,1)
    const retained=process.env.ADAOS_CW_ACTIVITY_ORDER_REFERENCE_RECEIPT
    assert.ok(retained,'Use the receipt from the separately qualified direct human order')
    const direct=JSON.parse(await readFile(retained,'utf-8')).checks.find(row=>
      row.check==='named_panel_order_derives_one_exact_brief_without_business_or_delivery_mutation')
    assert.equal(applied.matched.dispatch.outcome.publication_ref,direct.effect.publication_ref)
    assert.equal(applied.matched.dispatch.outcome.artifact_digest,direct.effect.artifact_digest)
    assert.equal(applied.matched.dispatch.outcome.semantic_digest,direct.effect.semantic_digest)
    assert.equal(current.inspection.design_revision.brief_digest,direct.design.brief_digest)
    exactIndependentEffect=true
  }
  checks.push({check:'named_panel_order_derives_one_exact_brief_without_business_or_delivery_mutation',
    effect:applied.matched.dispatch.outcome,design:current.inspection.design_revision,modelRequests:0,exactIndependentEffect})
  const rendered=[]
  const widgets=newOrder.map(ref=>'workspace-group-'+ref.slice('group:'.length))
  for(const [width,height,prefs] of [[1440,960,en],[390,844,ru]]){
    const witness=await openPage(width,height,prefs)
    const launch=witness.page.locator(`${toolbar} [data-command-id="open"]`)
    await launch.waitFor({timeout:60000})
    const [page]=await Promise.all([witness.context.waitForEvent('page',{timeout:65000}),launch.click({timeout:15000})])
    const result=page.locator(`[data-webui-widget-id="${focal}"]`)
    for(const [i,id] of widgets.entries()){
      await result.locator(`[data-webui-widget-id="${id}"]`).getByText(names[prefs.lang].toReversed()[i],{exact:true}).first().waitFor({timeout:50000})
    }
    const order=await result.evaluate((node,ids)=>[...node.querySelectorAll('[data-webui-widget-id]')]
      .map(child=>child.getAttribute('data-webui-widget-id')).filter(id=>ids.includes(id)),widgets)
    assert.deepEqual(order,widgets)
    const effective=await snapshot(page)
    assert.equal(effective.scenario,scenario);assert.equal(effective.revision,current.revision)
    rendered.push({width,language:prefs.lang,order,fingerprint:effective.fingerprint})
    await page.screenshot({path:path.join(output,`presentation-order-preview-${prefs.lang}.png`),animations:'disabled'})
    await witness.context.close()
  }
  assert.equal(rendered[0].fingerprint,rendered[1].fingerprint)
  checks.push({check:'ordinary_localized_preview_uses_the_same_approved_order_and_identical_owner_state',rendered})
}
