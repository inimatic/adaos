import assert from 'node:assert/strict'
import path from 'node:path'

const scenario='cw_native_independent_directories'
const initialTitle='Instruments', abandonedTitle='Serviceable instruments', acceptedTitle='Instrument catalog'
const enRequest=`Rename view "${initialTitle}" to "${abandonedTitle}" in English`
const ruRequest=`Переименуй представление «${initialTitle}» в «${acceptedTitle}» на английском`

export async function installedNativeEvolution({api,openPage,snapshot,output,checks,checkReversal=false}) {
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
  async function send(page,text,head) {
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
    assert.equal(prepared.observed.publication_ref,head.publication_ref)
    assert.equal(prepared.observed.generation,head.generation)
    return prepared.match
  }
  async function showReview(page,row,head,nextTitle,locale) {
    const trigger=page.locator('ion-button.pending-actions-trigger')
    await trigger.waitFor({timeout:15000})
    if(await trigger.getAttribute('aria-expanded')!=='true')await trigger.click({timeout:15000})
    const panel=page.locator('.pending-actions-panel:visible').last()
    const [option]=row.review.alternatives
    assert.equal(row.review.alternatives.length,1)
    assert.deepEqual(row.review.source,{revision:head.revision,semantic_digest:head.semantic_digest})
    const choice=panel.locator(`[data-review-choice="${option.choice_id}"]`)
    const delta=choice.locator('[data-review-property="title.en"]')
    await delta.waitFor({timeout:20000})
    assert.equal(await delta.locator('.before dt').innerText(),locale==='ru'?'До':'Before')
    assert.equal(await delta.locator('.after dt').innerText(),locale==='ru'?'После':'After')
    const beforeTitle=head.locale_titles.instruments_catalog.en
    assert.equal(await delta.locator('.before dd').innerText(),beforeTitle)
    assert.equal(await delta.locator('.after dd').innerText(),nextTitle)
    assert.deepEqual(option.facts,[{kind:'localized_text',subject_ref:'view:instruments_catalog',
      property:'title.en',before:beforeTitle,after:nextTitle,language:'en'}])
    assert.equal((await read()).publication_ref,head.publication_ref)
    return {entry:panel.locator('.pending-action-item').filter({has:page.locator(`[data-review-choice="${option.choice_id}"]`)}),option}
  }
  const initial=await read()
  assert.equal(initial.revision,'001');assert.equal(initial.decisions.length,0)
  assert.equal(initial.locale_titles.instruments_catalog.en,initialTitle)
  const wide=await openPage(1440,960,{lang:'en',theme:'light'})
  const original=await originalPreview(wide.page)
  const first=await send(wide.page,enRequest,initial)
  const abandoned=await showReview(wide.page,first,initial,abandonedTitle,'en')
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
  const current=await send(compact.page,ruRequest,initial)
  assert.notEqual(current.source.id,first.source.id)
  const selected=await showReview(compact.page,current,initial,acceptedTitle,'ru')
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
  async function rendersFor(head,shot) {
    const renders=[]
    for(const [width,height,lang,theme] of [[1440,960,'en','light'],[390,844,'ru','dark']]){
      const witness=await openPage(width,height,{lang,theme})
      const launch=witness.page.locator('[data-webui-widget-id="design-preview-commands"] [data-command-id="open"]')
      await launch.waitFor({timeout:60000})
      const [result]=await Promise.all([witness.context.waitForEvent('page',{timeout:65000}),launch.click({timeout:15000})])
      const collection=result.locator('[data-webui-widget-id="instruments_catalog"]')
      const caption=head.locale_titles.instruments_catalog[lang]
      await collection.getByText(caption,{exact:true}).first().waitFor({timeout:60000})
      await collection.locator('[data-record-id="I1"]').waitFor({timeout:25000})
      const rendered=await snapshot(result)
      assert.equal(rendered.scenario,scenario);assert.equal(rendered.revision,head.revision)
      renders.push({lang,caption,fingerprint:rendered.fingerprint,revision:rendered.revision})
      await result.screenshot({path:path.join(output,`${shot}-${lang}.png`),animations:'disabled'})
      await witness.context.close()
    }
    return renders
  }
  const renders=await rendersFor(next,'installed-native-successor')
  const durable=await read()
  assert.equal(durable.publication_ref,next.publication_ref)
  assert.equal(durable.generation,next.generation)
  assert.equal(durable.decisions.length,2)
  assert.equal(durable.provider_attempts,0)
  checks.push({check:'current_exact_accepted_native_prototype_reopens_in_both_languages',renders,withoutNewInference:true})

  if(checkReversal){
    const inspector=await openPage(1440,960,{lang:'en',theme:'light'})
    const mode=inspector.page.locator('[data-webui-widget-id="activity-builder-mode"]')
    await mode.getByRole('tab',{name:'Pro',exact:true}).click({timeout:60000})
    let inspect=inspector.page.locator('[data-webui-widget-id="design-preview-commands"] [data-command-id="semantic-inspector"]')
    await inspector.page.locator('[data-webui-widget-id="design-preview-commands"]').waitFor({timeout:20000})
    if(!await inspect.isVisible()){
      await inspector.page.locator('[data-webui-widget-id="design-preview-commands"] .auto-overflow__more').click({timeout:15000})
      inspect=inspector.page.locator('ion-popover [data-command-id="semantic-inspector"]:visible').last()
    }
    await inspect.click({timeout:15000})
    const writes=inspector.page.locator('[data-webui-widget-id="design-semantic-writes"]')
    await writes.getByText(JSON.stringify(initialTitle),{exact:true}).first().waitFor({timeout:45000})
    await writes.getByText(JSON.stringify(acceptedTitle),{exact:true}).first().waitFor({timeout:15000})
    await writes.getByText('view:instruments_catalog',{exact:true}).first().waitFor({timeout:15000})
    assert.equal((await read()).publication_ref,next.publication_ref)
    assert.equal((await read()).generation,next.generation)
    await inspector.page.screenshot({path:path.join(output,'installed-native-pro-exact-receipt.png'),animations:'disabled'})
    checks.push({check:'existing_pro_inspector_reads_native_committed_write_set_without_effect',revision:next.revision,
      before:initialTitle,after:acceptedTitle,ref:'view:instruments_catalog'})
    await inspector.context.close()

    const undo=await openPage(390,844,{lang:'ru',theme:'dark'})
    const turn=await send(undo.page,'Отмени последнее переименование',next)
    const decision=await showReview(undo.page,turn,next,initialTitle,'ru')
    await undo.page.screenshot({path:path.join(output,'installed-native-reversal-review.png'),animations:'disabled'})
    await decision.entry.getByRole('button',{name:'Применить изменение'}).press('Enter',{timeout:15000})
    const inverse=await waitFor(state=>state.decisions.find(row=>row.interaction_id===turn.interaction_id && row.dispatch?.status==='succeeded'),
      'Reviewed reversal must commit a new publication rather than reselect the old one')
    const last=inverse.observed
    assert.equal(last.revision,'003');assert.equal(last.generation,next.generation+1)
    assert.notEqual(last.publication_ref,initial.publication_ref)
    assert.deepEqual(last.lineage,[last.publication_ref,next.publication_ref,initial.publication_ref])
    assert.deepEqual(last.locale_titles,initial.locale_titles)
    assert.equal(last.semantic_digest,initial.semantic_digest)
    assert.equal(inverse.match.dispatch.outcome.publication_ref,last.publication_ref)
    assert.equal(inverse.match.dispatch.attempt_count,1)
    assert.equal(last.same_runtime_records,true);assert.equal(last.same_source_tree,true);assert.equal(last.same_delivery,true)
    await undo.context.close()
    const reversalRenders=await rendersFor(last,'installed-native-reversal')
    checks.push({check:'ordinary_reviewed_inverse_creates_new_native_revision_and_renders_original_meaning',
      revision:last.revision,lineage:last.lineage,durableSource:turn.source,renders:reversalRenders,recordsPreserved:true})
  }
}
