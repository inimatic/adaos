import assert from 'node:assert/strict'
import path from 'node:path'

const scenario='cw_native_pm'
const request='Предложи короткую подсказку для этапа «Запуск» на русском: проще и короче.'
const prior='Можно вернуться к сведениям о {work}, не принимая решение.'
const suggested='Сверьте {work} перед выбором.'
const authored='Можно проверить {work} без приёмки.'
const refinement='Уточнение: '+authored
const chat='[data-webui-widget-id="design-conversation-side-task"]'
const toolbar='[data-webui-widget-id="design-preview-commands"]'

export async function installedNativeActivityAdvice({api,openPage,snapshot,output,checks,checkCoach=false}) {
  const read=()=>api('/fixture/installed-native-evolution')
  const original=await read()
  assert.equal(original.revision,'001');assert.equal(original.decisions.length,0)
  assert.equal(original.translations.ru,prior);assert.equal(original.synthetic_provider_attempts,0)
  assert.equal(original.oracle.synthetic_reviewed_reference,true)
  const en={lang:'en',theme:'light'},ru={lang:'ru',theme:'dark'}
  const initial=await openPage(1440,960,ru)
  await initial.page.locator('[data-webui-widget-id="design-preview-inline"] [data-preview-status="ready"]').waitFor({timeout:75000})
  const send=async(witness,text)=>{
    const composer=witness.page.locator(`${chat} textarea`)
    await composer.fill(text,{timeout:25000});await composer.press('Enter')
  }
  const observe=async(predicate,message)=>{
    for(let i=0;i<120;i++){
      const state=await read()
      assert.equal(state.real_inference_calls,0)
      assert.equal(state.provider_attempts,0,'No generic provider fallback is permitted')
      const row=predicate(state)
      if(row)return {state,row}
      await new Promise(resolve=>setTimeout(resolve,500))
    }
    assert.fail(message)
  }
  const unchanged=(state)=>{
    assert.equal(state.publication_ref,original.publication_ref)
    assert.equal(state.generation,original.generation)
    assert.equal(state.brief_digest,original.brief_digest)
    assert.deepEqual(state.translations,original.translations)
  }
  await send(initial,request.replace('Запуск','Несуществующий этап'))
  await initial.page.locator(chat).getByText(/Укажите видимое название одного этапа/i).waitFor({timeout:40000})
  assert.deepEqual(await read(),original)
  await send(initial,request)
  const proposed=await observe(state=>state.decisions.find(row=>row.source.text===request&&!row.dispatch),
    'Ordinary chat must generate one scoped tip review on the current edition')
  unchanged(proposed.state)
  assert.equal(proposed.row.source.thread_id,'prompt-project:scenario:'+scenario)
  assert.equal(proposed.row.source.role,'user')
  assert.equal(proposed.state.synthetic_provider_attempts,1)
  assert.deepEqual(proposed.state.admitted_model_requests,[{scope:{write_masks:[{ref:'moment:launch',properties:['advice.ru']}],
    max_ops:1,operation_kinds:['activity.moment.advice.set']},context_keys:['ref','template_parameters','values'],parameter_names:['work']}])
  const fact={kind:'localized_text',subject_ref:'moment:launch',property:'advice.ru',language:'ru',before:prior,after:suggested}
  const [first]=proposed.row.review.alternatives
  assert.deepEqual(first.facts,[fact])
  await initial.context.close()

  const compact=await openPage(390,844,ru)
  async function review(witness,option,text,name,lang='ru'){
    const trigger=witness.page.locator('ion-button.pending-actions-trigger')
    await trigger.waitFor({timeout:20000})
    if(await trigger.getAttribute('aria-expanded')!=='true')await trigger.click({timeout:15000})
    const panel=witness.page.locator('.pending-actions-panel:visible').last()
    await panel.getByText(/Изменится только необязательная подсказка/i).first().waitFor({timeout:20000})
    const typed=panel.locator(`[data-review-choice="${option.choice_id}"] [data-review-property="advice.ru"]`)
    await typed.waitFor({timeout:20000})
    assert.equal(await typed.locator('.before dd').innerText(),prior)
    assert.equal(await typed.locator('.after dd').innerText(),text)
    assert.equal(await typed.locator('.before dt').innerText(),lang==='ru'?'До':'Before')
    assert.equal(await typed.locator('.after dt').innerText(),lang==='ru'?'После':'After')
    if(checkCoach){
      await panel.getByText(/Если уточните текст, сохраните \{work\}/i).first().waitFor({timeout:15000})
      assert.equal(await typed.locator('.fact-label').innerText(),lang==='ru'?'Необязательная подсказка · русский':'Optional tip · Russian')
      const note=typed.getByRole('note')
      assert.deepEqual(await note.locator('code').allTextContents(),['{work}'])
      assert.ok((await note.innerText()).includes(lang==='ru'?'Переменные из данных':'Data variables'))
      assert.ok(!(await note.innerText()).includes('Наблюдение за операцией'))
    }
    unchanged(await read())
    await witness.page.screenshot({path:path.join(output,`${name}.png`),animations:'disabled'})
    return panel
  }
  if(checkCoach){
    const wide=await openPage(1440,960,en)
    await review(wide,first,suggested,'native-tip-model-review-en','en')
    await wide.context.close()
  }
  const originalPanel=await review(compact,first,suggested,'native-tip-model-review')
  checks.push({check:'ordinary_model_tip_suggestion_is_one_localized_template_without_context_records',
    typedEffect:fact,source:proposed.row.source,admittedScope:proposed.state.admitted_model_requests[0],
    unknownStageNoEffect:true,realInferenceCalls:0,
    ...(checkCoach?{separateVariablesVisible:[['en',1440],['ru',390]],rawDataNotDisclosed:true}:{})})
  await originalPanel.getByText(/Хотите предложить свой текст/i).first().waitFor({timeout:15000})
  await originalPanel.getByRole('button',{name:/Уточнить запрос/i}).press('Enter',{timeout:15000})
  const declined=await observe(state=>state.decisions.find(row=>row.interaction_id===proposed.row.interaction_id&&row.dispatch?.status==='cancelled'),
    'Refine must close the original proposal without applying it')
  assert.equal(declined.row.dispatch.outcome.reason_code,'semantic_option_refinement_requested')
  unchanged(declined.state)

  const topic=await openPage(1440,960,ru)
  await send(topic,'Уточнение: Посторонняя надпись')
  await topic.page.locator(chat).getByText(/сохраните те же переменные в фигурных скобках/i).waitFor({timeout:40000})
  const refused=await read();unchanged(refused)
  assert.equal(refused.synthetic_provider_attempts,1);assert.equal(refused.decisions.length,1)
  await send(topic,refinement)
  const next=await observe(state=>state.decisions.find(row=>row.source.text===refinement&&!row.dispatch),
    'The original chat must produce a separate review of the exact user-authored text')
  unchanged(next.state)
  assert.equal(next.state.synthetic_provider_attempts,1)
  assert.equal(next.state.decisions.length,2)
  assert.notEqual(next.row.interaction_id,proposed.row.interaction_id)
  assert.equal(next.row.source.thread_id,proposed.row.source.thread_id)
  assert.deepEqual(next.row.review.source,proposed.row.review.source)
  const [replacement]=next.row.review.alternatives
  assert.deepEqual(replacement.facts,[{...fact,after:authored}])
  assert.notEqual(replacement.effect_digest,first.effect_digest)
  await topic.context.close()
  const replacementPanel=await review(compact,replacement,authored,'native-tip-human-refinement')
  checks.push({check:'supplemental_copy_refinement_keeps_typed_variables_and_requires_a_new_decision',
    originalRefused:declined.row.source,humanTurn:next.row.source,typedEffect:replacement.facts[0],missingVariableRefused:true,newModelRequests:0})
  await replacementPanel.getByRole('button',{name:'Применить изменение'}).press('Enter',{timeout:15000})
  const applied=await observe(state=>state.decisions.find(row=>row.interaction_id===next.row.interaction_id&&row.dispatch?.status==='succeeded'),
    'The keyboard decision must commit exactly one tip in a new revision')
  const state=applied.state
  assert.equal(state.revision,'002');assert.equal(state.generation,original.generation+1)
  assert.deepEqual(state.lineage,[state.publication_ref,original.publication_ref])
  assert.deepEqual(state.translations,{...original.translations,ru:authored})
  assert.equal(applied.row.dispatch.attempt_count,1)
  assert.equal(applied.row.dispatch.actor_id,'user:cw-preview-owner')
  assert.equal(state.synthetic_provider_attempts,1)
  for(const key of ['same_document_except_admitted_tip','same_brief_except_admitted_tip','same_typed_template_data_and_required_guidance',
    'same_english_dictionary','same_change_requirements','same_source_scope','same_source_tree','runtime_records_match_start',
    'same_automation','same_delivery'])assert.equal(state[key],true,key)
  assert.equal(state.inspection.status,'verified');assert.equal(state.inspection.write_count,1)
  assert.equal(state.inspection.design_revision.previous_brief_ref,original.brief_ref)
  assert.equal(state.inspection.design_revision.brief_ref,state.brief_ref)
  assert.equal(state.inspection.design_revision.decision.option_id,replacement.choice_id)
  await compact.context.close()
  checks.push({check:'keyboard_confirmation_commits_only_the_scoped_contextual_tip',effect:applied.row.dispatch.outcome,
    design:state.inspection.design_revision,unchangedOutsideTip:true})

  const rendered=[]
  for(const [width,height,prefs] of [[1440,960,en],[390,844,ru]]){
    const witness=await openPage(width,height,prefs)
    const launch=witness.page.locator(`${toolbar} [data-command-id="open"]`)
    await launch.waitFor({timeout:60000})
    const [page]=await Promise.all([witness.context.waitForEvent('page',{timeout:65000}),launch.click({timeout:15000})])
    const expected=state.oracle.expected[prefs.lang]
    const peer=page.locator('[data-region-peer="result"]')
    const heading=page.locator(`[data-webui-widget-id="${state.oracle.heading}"]`)
    const description=heading.locator('.group-description')
    const inline=heading.locator('.group-advice-inline'),disclosure=heading.locator('.group-advice-disclosure')
    if(await peer.isVisible())await peer.click()
    await heading.getByRole('heading',{name:expected.purpose,exact:true}).waitFor({timeout:50000})
    assert.equal((await description.innerText()).trim(),expected.guidance)
    let visibleTip
    if(prefs.lang==='ru'){
      const summary=disclosure.locator('summary')
      await summary.waitFor({timeout:15000})
      assert.equal((await summary.innerText()).trim(),'Подсказка')
      assert.equal(await inline.isVisible(),false)
      assert.equal(await disclosure.locator('p').isVisible(),false)
      await summary.press('Space')
      visibleTip=(await disclosure.locator('p').innerText()).trim()
      assert.equal(visibleTip,'Можно проверить Наблюдение за операцией без приёмки.')
    }else{
      await inline.waitFor({timeout:15000});assert.equal(await disclosure.isVisible(),false)
      visibleTip=(await inline.innerText()).trim()
      assert.ok(visibleTip.endsWith(expected.advice))
    }
    assert.equal((await description.innerText()).trim(),expected.guidance)
    const effective=await snapshot(page)
    const owner=await api('/fixture/receipts'), materializer=owner.current_rebuild_receipt?.identity
    assert.equal(effective.scenario,scenario);assert.equal(effective.revision,state.revision)
    assert.equal(owner.authority_head,state.revision)
    assert.equal(owner.preview_target.revision,state.revision)
    assert.equal(owner.preview_target.stage,'prototype')
    assert.equal(materializer.webspace_id,effective.webspace)
    assert.equal(materializer.scenario_id,scenario);assert.equal(materializer.revision,state.revision)
    assert.equal(effective.fingerprint,materializer.source_fingerprint)
    rendered.push({width,language:prefs.lang,tip:visibleTip,guidance:expected.guidance,fingerprint:effective.fingerprint})
    await page.screenshot({path:path.join(output,`native-tip-preview-${prefs.lang}.png`),animations:'disabled'})
    await witness.context.close()
  }
  assert.equal(rendered[0].fingerprint,rendered[1].fingerprint)
  checks.push({check:'same_approved_edition_renders_typed_locale_values_and_adapts_only_the_optional_tip',rendered})
}
