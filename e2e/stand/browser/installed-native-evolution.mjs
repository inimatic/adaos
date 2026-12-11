import assert from 'node:assert/strict'
import path from 'node:path'

const scenario='cw_native_independent_directories'
const initialTitle='Instruments', abandonedTitle='Serviceable instruments', acceptedTitle='Instrument catalog'
const enRequest=`Rename view "${initialTitle}" to "${abandonedTitle}" in English`
const ruRequest=`Переименуй представление «${initialTitle}» в «${acceptedTitle}» на английском`

export async function installedNativeEvolution({api,openPage,snapshot,output,checks}) {
  const read=()=>api('/fixture/installed-native-evolution')
  async function waitFor(test, label) {
    for(let i=0;i<100;i++){
      const observed=await read()
      assert.equal(observed.provider_attempts,0,'The exact conversational edit must not acquire a model')
      const match=test(observed)
      if(match)return {observed,match}
      await new Promise(resolve=>setTimeout(resolve,500))
    }
    assert.fail(label)
  }
  async function originalPreview(page) {
    const panel=page.locator('[data-webui-widget-id="design-preview-inline"]')
    await panel.locator('[data-preview-status="ready"]').waitFor({timeout:75000})
    const iframe=panel.locator('iframe')
    await iframe.waitFor({state:'visible',timeout:15000})
    const child=await(await iframe.elementHandle()).contentFrame()
    await child.locator('[data-webui-widget-id="instruments_catalog"] [data-record-id="I1"]').waitFor({timeout:25000})
    const observed=await snapshot(child)
    assert.equal(observed.scenario,scenario)
    assert.equal(observed.revision,'001')
    return observed
  }
  async function send(page,text) {
    const companion=page.locator('[data-webui-widget-id="design-conversation-side-task"] textarea')
    const peer=page.locator('[data-region-peer="conversation"]')
    if(page.viewportSize().width<=600){
      await peer.waitFor({timeout:60000})
      if(!await companion.isVisible())await peer.click({timeout:15000})
    }
    await companion.fill(text,{timeout:25000})
    await companion.press('Enter')
    const prepared=await waitFor(state=>state.decisions.find(row=>row.source.text===text && !row.dispatch),
      'Ordinary typed Builder chat must create a proposal in the owning topic')
    assert.equal(prepared.match.source.role,'user')
    assert.equal(prepared.match.source.thread_id,'prompt-project:scenario:'+scenario)
    assert.equal(prepared.match.source.webspace_id,'desktop')
    assert.equal(prepared.observed.revision,'001')
    assert.equal(prepared.observed.generation,prepared.observed.initial_generation)
    return prepared.match
  }
  async function showReview(page,row,nextTitle,locale) {
    const trigger=page.locator('ion-button.pending-actions-trigger')
    await trigger.waitFor({timeout:15000})
    if(await trigger.getAttribute('aria-expanded')!=='true')await trigger.click({timeout:15000})
    const panel=page.locator('.pending-actions-panel:visible').last()
    const [option]=row.review.alternatives
    assert.equal(row.review.alternatives.length,1)
    const choice=panel.locator(`[data-review-choice="${option.choice_id}"]`)
    const delta=choice.locator('[data-review-property="title.en"]')
    await delta.waitFor({timeout:20000})
    assert.equal(await delta.locator('.before dt').innerText(),locale==='ru'?'До':'Before')
    assert.equal(await delta.locator('.after dt').innerText(),locale==='ru'?'После':'After')
    assert.equal(await delta.locator('.before dd').innerText(),initialTitle)
    assert.equal(await delta.locator('.after dd').innerText(),nextTitle)
    assert.deepEqual(option.facts,[{kind:'localized_text',subject_ref:'view:instruments_catalog',
      property:'title.en',before:initialTitle,after:nextTitle,language:'en'}])
    assert.equal((await read()).revision,'001')
    return {entry:panel.locator('.pending-action-item').filter({has:page.locator(`[data-review-choice="${option.choice_id}"]`)}),option}
  }
  const initial=await read()
  assert.equal(initial.revision,'001');assert.equal(initial.decisions.length,0)
  assert.equal(initial.locale_titles.instruments_catalog.en,initialTitle)
  const wide=await openPage(1440,960,{lang:'en',theme:'light'})
  const original=await originalPreview(wide.page)
  const first=await send(wide.page,enRequest)
  const abandoned=await showReview(wide.page,first,abandonedTitle,'en')
  await wide.page.screenshot({path:path.join(output,'installed-native-first-exact-review-en.png'),animations:'disabled'})
  await abandoned.entry.getByRole('button',{name:'Refine the request'}).click({timeout:15000})
  const refined=await waitFor(state=>state.decisions.find(row=>row.interaction_id===first.interaction_id && row.dispatch?.status==='cancelled'),
    'Refining must cancel the prior exact choice')
  assert.equal(refined.observed.revision,'001');assert.equal(refined.observed.generation,initial.generation)
  assert.equal(refined.observed.semantic_digest,initial.semantic_digest)
  assert.equal(refined.observed.same_source_tree,true)
  checks.push({check:'installed_builder_ordinary_chat_review_and_refine_without_changes',original,proposal:abandoned.option,
    durableOriginalMessage:first.source,refinement:refined.match.dispatch})
  await wide.context.close()

  const compact=await openPage(390,844,{lang:'ru',theme:'dark'})
  const current=await send(compact.page,ruRequest)
  assert.notEqual(current.source.id,first.source.id)
  const selected=await showReview(compact.page,current,acceptedTitle,'ru')
  await compact.page.screenshot({path:path.join(output,'installed-native-refined-review-ru.png'),animations:'disabled'})
  const confirm=selected.entry.getByRole('button',{name:'Применить изменение'})
  await confirm.scrollIntoViewIfNeeded({timeout:15000})
  await confirm.press('Enter',{timeout:15000})
  const accepted=await waitFor(state=>state.decisions.find(row=>row.interaction_id===current.interaction_id && row.dispatch?.status==='succeeded'),
    'An explicit keyboard decision must commit exactly one owner successor')
  const {observed:next,match:{dispatch}}=accepted
  assert.equal(next.revision,'002');assert.equal(next.generation,initial.generation+1)
  assert.equal(next.semantic_digest,selected.option.candidate_digest)
  assert.equal(next.artifact_digest,dispatch.outcome.artifact_digest)
  assert.equal(next.publication_ref,dispatch.outcome.publication_ref)
  assert.equal(dispatch.attempt_count,1)
  assert.equal(dispatch.outcome.model_calls,0)
  assert.equal(dispatch.actor_id,'user:cw-preview-owner')
  assert.deepEqual(next.lineage,[next.publication_ref,initial.publication_ref])
  assert.equal(next.same_source_tree,true);assert.equal(next.same_runtime_records,true)
  assert.equal(next.same_delivery,true);assert.equal(next.automation_status,initial.automation_status)
  assert.equal(next.stable,initial.stable)
  assert.deepEqual(next.locale_titles,{...initial.locale_titles,
    instruments_catalog:{...initial.locale_titles.instruments_catalog,en:acceptedTitle}})
  await compact.context.close()
  checks.push({check:'one_canonical_native_successor_after_explicit_human_choice',original:initial.publication_ref,current:next.publication_ref,
    newMessage:current.source,semanticDigest:next.semantic_digest,revision:next.revision,dispatch,recordsPreserved:true,scenarioFilesUntouched:true})

  // Open the accepted current head using the installed Builder action, not
  // a fixture materialization or a fabricated URL to the generated child.
  const renders=[]
  for(const [width,height,lang,theme] of [[1440,960,'en','light'],[390,844,'ru','dark']]){
    const witness=await openPage(width,height,{lang,theme})
    const launch=witness.page.locator('[data-webui-widget-id="design-preview-commands"] [data-command-id="open"]')
    await launch.waitFor({timeout:60000})
    const [result]=await Promise.all([witness.context.waitForEvent('page',{timeout:65000}),launch.click({timeout:15000})])
    const collection=result.locator('[data-webui-widget-id="instruments_catalog"]')
    const caption=lang==='ru'?initial.locale_titles.instruments_catalog.ru:acceptedTitle
    await collection.getByText(caption,{exact:true}).first().waitFor({timeout:60000})
    await collection.locator('[data-record-id="I1"]').waitFor({timeout:25000})
    const rendered=await snapshot(result)
    assert.equal(rendered.scenario,scenario);assert.equal(rendered.revision,next.revision)
    renders.push({lang,caption,fingerprint:rendered.fingerprint,revision:rendered.revision})
    await result.screenshot({path:path.join(output,`installed-native-successor-${lang}.png`),animations:'disabled'})
    await witness.context.close()
  }
  const durable=await read()
  assert.equal(durable.publication_ref,next.publication_ref)
  assert.equal(durable.generation,next.generation)
  assert.equal(durable.decisions.length,2)
  assert.equal(durable.provider_attempts,0)
  checks.push({check:'current_exact_accepted_native_prototype_reopens_in_both_languages',renders,withoutNewInference:true})
}
