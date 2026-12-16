import copy

import pytest

from adaos.services.builder.source_obligations import inventory, interpretation_findings, derived_constraints
from adaos.services.builder.source_literals import literal_inventory, literal_coverage
from adaos.services.builder.task_interpretation import _attribute_literal, admit_interpretation, TaskInterpretationRejected
from adaos.services.builder.task_spec import compile_task_spec
from adaos.services.builder_intent import capture_intent, compile_prototype_brief


def prepared():
    lines=['Account A1: name Alice. Account B2: name Bob.',
        'Ticket T1 belongs to account A1; status open, note "Needs review".',
        'Show a clear warning "Sample data".',
        'Copy C1 for account A1: created_at 2026-10-29, version v1. This is creation date, not verification date.',
        'Provide Resolve command changing status from open to accepted.']
    intent=capture_intent('\n'.join(lines),project_ref='project:obligations',locale='en')
    task=compile_task_spec(intent,compile_prototype_brief(intent))
    facts=[]
    for clause,subject,field,value,record,phrase in [
        (1,'A1','name','Alice','Account A1: name Alice','name Alice'),
        (1,'B2','name','Bob','Account B2: name Bob','name Bob'),
        (2,'T1','status','open',lines[1].rstrip('.'),'status open'),
        (2,'T1','note','Needs review',lines[1].rstrip('.'),'note "Needs review"'),
        (4,'C1','created_at','2026-10-29',lines[3].split('. ')[0],'created_at 2026-10-29'),
        (4,'C1','version','v1',lines[3].split('. ')[0],'version v1')]:
        facts.append({'clause_ids':[f'clause:{clause:03d}'],'subject':subject,'field':field,
            'source_field':field,'value':value,'record_evidence':record,'field_evidence':phrase})
    proposal={'schema':'adaos.builder.task_interpretation.v1','source_digest':intent['digest'],
        'clause_roles':[{'clause_id':f'clause:{i:03d}','roles':roles} for i,roles in enumerate(
            [['fact'],['fact'],['product'],['fact'],['product']],1)],
        'requirements':[
            {'id':'warning','clause_ids':['clause:003'],'statement':lines[2],'kind':'ui','operation':None,
                'verification_family':'layout','supersedes':[]},
            {'id':'resolve','clause_ids':['clause:005'],'statement':lines[4],'kind':'behavior','operation':'transition',
                'verification_family':'transition','supersedes':[]}],
        'facts':facts,'transitions':[{'clause_ids':['clause:005'],'requirement_id':'resolve','command_label':'Resolve',
            'field':'status','from_value':'open','to_value':'accepted','preserve_other_fields':False}],
        'constraints':[{'clause_ids':['clause:003'],'kind':'visible_text','subject':'','values':['Sample data']}],
        'questions':[],'design_freedom':[]}
    return intent,task,proposal


def document(brief):
    def field(identity,label):return {'id':identity,'label':{'en':label}}
    transition=brief['task_contract']['transitions'][0]
    return {'title':{'en':'Test'},'resources':[
        {'id':'accounts','fields':[field('name','Name')],'records':[{'id':'A1','name':'Alice'},{'id':'B2','name':'Bob'}]},
        {'id':'tickets','fields':[field('status','Status'),field('note','Note'),field('account_ref','Account')],
            'records':[{'id':'T1','status':'open','note':'Needs review','account_ref':'A1'}],
            'read_only_when':{'field_ref':'status','operator':'not_equals','value':'open'}},
        {'id':'copies','fields':[field('created_at','Creation date'),field('version','Version'),field('account_ref','Account')],
            'records':[{'id':'C1','created_at':'2026-10-29','version':'v1','account_ref':'A1'}]}],
        'views':[{'id':'copies','resource_ref':'copies','role':'collection','title':{'en':'Sample data'},
                  'field_refs':['created_at','version','account_ref']},
                 {'id':'edit','resource_ref':'tickets','role':'editor','field_refs':['status']}],
        'commands':[{'id':'resolve','view_ref':'edit','kind':'transition','label':{'en':'Resolve'},
                     'fixed_values':{'status':'accepted'},'input_field_refs':[]}],
        'relationships':[{'id':identity,'from_resource_ref':identity,'from_field_ref':'account_ref',
            'to_resource_ref':'accounts','to_field_ref':'id','cardinality':'many_to_one'} for identity in ['tickets','copies']],
        'requirement_bindings':[{'requirement_ref':transition['requirement_id'],'semantic_refs':['command:resolve']}]}


@pytest.mark.parametrize('mutation,code',[('reverse','direction_mismatch'),('note','source_record_attribute_unextracted'),
                                       ('disclosure','source_disclosure_unextracted')])
def test_independent_obligations_inside_one_clause_cannot_be_dropped_or_reversed(mutation,code):
    intent,task,proposal=prepared()
    admit_interpretation(task,proposal,intent)
    if mutation=='reverse':
        row=proposal['transitions'][0];row['from_value'],row['to_value']=row['to_value'],row['from_value']
    elif mutation=='note':proposal['facts']=[row for row in proposal['facts'] if row['source_field']!='note']
    else:proposal['constraints']=[]
    with pytest.raises(TaskInterpretationRejected) as caught:admit_interpretation(task,proposal,intent)
    assert any(code in row['code'] for row in caught.value.findings)


def test_core_derives_associations_and_meanings_from_source_without_new_proposal_fields():
    intent,task,proposal=prepared()
    _,brief=admit_interpretation(task,proposal,intent)
    rows=brief['task_contract']['constraints']
    assert {(row['subject'],row['values'][0]) for row in rows if row['kind']=='record_association'}=={('T1','A1'),('C1','A1')}
    assert next(row for row in rows if row['kind']=='field_display_meaning')['source_field']=='created_at'
    data=inventory(intent['statement'],intent['digest'])
    assert not data['unresolved'] and not data['general_source_completeness_proven']
    assert all(intent['statement'][row['start']:row['end']] for row in data['atoms'])


def test_generic_hyphenated_prose_with_an_article_does_not_invent_record_identities():
    assert not inventory('Offer a pre-release for a recipient.', 'sha256:' + '0' * 64)['atoms']
    atoms = inventory('ticket-1 belongs to a T2.', 'sha256:' + '0' * 64)['atoms']
    assert [(row['subject'], row['values']) for row in atoms] == [('ticket-1', ['T2'])]


@pytest.mark.parametrize('mutation,code',[('ticket','record_association_mismatch'),('copy','record_association_mismatch'),
                                       ('label','field_display_meaning_mismatch'),('hidden','field_display_meaning_not_visible')])
def test_structurally_valid_wrong_associations_and_date_meaning_fail_independent_source_acceptance(mutation,code):
    from adaos.services.builder.task_acceptance import task_candidate_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    source=document(brief)
    assert not task_candidate_findings(source,brief)
    if mutation in {'ticket','copy'}:source['resources'][1 if mutation=='ticket' else 2]['records'][0]['account_ref']='B2'
    elif mutation=='label':source['resources'][2]['fields'][0]['label']={'en':'Verification date'}
    else:source['views'][0]['field_refs'].remove('created_at')
    assert any(code in row['code'] for row in task_candidate_findings(source,brief))


@pytest.mark.parametrize('label',['Creation date','Created at','Created'])
def test_display_meaning_is_not_one_hardcoded_caption(label):
    from adaos.services.builder.task_acceptance import task_candidate_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    source=document(brief);source['resources'][2]['fields'][0]['label']={'en':label}
    assert not task_candidate_findings(source,brief)


@pytest.mark.parametrize('label', ['Дата создания копии', 'Когда создана', 'Создано', 'Время создания резервной копии'])
def test_ru_compositional_captions_preserve_source_meaning_without_exact_label_allowlist(label):
    from adaos.services.builder.task_acceptance import task_candidate_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    # This fixture's source locale is EN. Test the RU display projection without
    # changing its independent facts or the admitted timestamp meaning.
    source=document(brief)
    for resource in source['resources']:
        for field in resource['fields']:
            field['label']['en']=label if field['id']=='created_at' else field['label']['en']
    assert not task_candidate_findings(source,brief)
    constraint=next(row for row in brief['task_contract']['constraints'] if row['kind']=='field_display_meaning')
    assert 'allowed_labels' not in constraint
    assert constraint['label_policy']['general_label_semantics_proven'] is False


@pytest.mark.parametrize('label', ['Дата проверки', 'Дата проверки копии', 'When verified', 'Backup verification date'])
def test_wrong_timestamp_meaning_still_fails(label):
    from adaos.services.builder.task_acceptance import task_candidate_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    source=document(brief);source['resources'][2]['fields'][0]['label']={'en':label}
    assert any(row['code']=='task.field_display_meaning_mismatch' for row in task_candidate_findings(source,brief))


@pytest.mark.parametrize('label', ['Не дата создания', 'Дата создания или проверки', 'Дата', 'Момент появления',
                                  'Date not created', 'Created after verification', 'Creation completed'])
def test_unknown_negated_or_mixed_captions_require_review_not_automatic_paid_repair(label):
    from adaos.services.builder.task_acceptance import task_candidate_findings
    from adaos.services.builder.repair_diagnosis import compile_repair_diagnosis
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    source=document(brief);source['resources'][2]['fields'][0]['label']={'en':label}
    findings=task_candidate_findings(source,brief)
    assert [row['code'] for row in findings]==['task.field_display_meaning_unresolved']
    diagnosis=compile_repair_diagnosis(candidate_digest='candidate',findings=findings,
        parent={'generation_plan_id':'generation-plan:example','task_spec_ref':'task:example'},compiler_digest='compiler')
    assert not diagnosis['paid_candidate_repair_allowed']
    assert diagnosis['next_actions']==['review_display_grammar']


def test_legacy_caption_allowlist_requires_explicit_task_readmission():
    from adaos.services.builder.source_obligations import contract_obligation_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    contract=brief['task_contract']
    row=next(row for row in contract['constraints'] if row['kind']=='field_display_meaning')
    row.pop('label_policy');row['allowed_labels']=['Creation date']
    assert any(row['code']=='task.source_expectations_readmission_required'
               for row in contract_obligation_findings(contract,require_derived=True))


def test_reverse_relationship_declaration_preserves_the_same_source_association():
    from adaos.services.builder.task_acceptance import task_candidate_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    source=document(brief)
    for row in source['relationships']:
        row['from_resource_ref'],row['to_resource_ref']=row['to_resource_ref'],row['from_resource_ref']
        row['from_field_ref'],row['to_field_ref']=row['to_field_ref'],row['from_field_ref']
        row['cardinality']='one_to_many'
    assert not task_candidate_findings(source,brief)


def test_quoted_associations_and_search_instructions_are_not_initial_record_links():
    statement='Search for account A1. Show a warning "Ticket T1 belongs to account B2".'
    rows=inventory(statement,'source:test')
    assert [row['kind'] for row in rows['atoms']]==['visible_text']


def notice_example(statement):
    task_text = "Build a directory.\n" + statement
    intent = capture_intent(task_text, project_ref="project:notice-examples")
    task = compile_task_spec(intent, compile_prototype_brief(intent))
    value = {"schema": "adaos.builder.task_interpretation.v1", "source_digest": intent["digest"],
             "clause_roles": [{"clause_id": "clause:001", "roles": ["product"]},
                              {"clause_id": "clause:002", "roles": ["design"]}],
             "requirements": [{"id": "directory", "clause_ids": ["clause:001"], "statement": "Build a directory.",
                               "kind": "ui", "operation": None, "verification_family": "layout", "supersedes": []}],
             "facts": [], "transitions": [], "constraints": [], "questions": [], "design_freedom": [statement]}
    return intent, task, value


@pytest.mark.parametrize(("statement", "sample"), [
    ('For example, show a notice "Sample data only".', "Sample data only"),
    ('E.g. show a notice "Sample data only".', "Sample data only"),
    ('You could show a notice "Sample data only".', "Sample data only"),
    ('Show a notice "Sample data only", optional.', "Sample data only"),
    ('Например, покажи пояснение «Данные для примера».', "Данные для примера"),
])
def test_illustrative_notice_does_not_add_a_prototype_or_automation_obligation(statement, sample):
    import json
    from adaos.services.builder.task_interpretation import interpretation_messages

    intent, task, value = notice_example(statement)
    evidence = inventory(intent["statement"], intent["digest"])
    assert not evidence["atoms"] and not evidence["unresolved"]
    [optional] = evidence["contextual_notices"]
    assert optional["reason"] == "illustrative_display_copy" and optional["values"] == [sample]
    request = json.loads(interpretation_messages(task)[-1]["content"])["interpretation_request"]
    assert request["source_obligation_inventory"] == evidence
    assert "reversible design" in evidence["contextual_notice_policy"]
    original = copy.deepcopy(value)
    _, brief = admit_interpretation(task, value, intent)
    assert value == original and len(brief["task_contract"]["requirements"]) == 1
    assert not brief["task_contract"]["constraints"] and not brief["task_contract"]["facts"] and not brief["operations"]
    value["constraints"] = [{"clause_ids": ["clause:002"], "kind": "visible_text", "subject": "", "values": [sample]}]
    with pytest.raises(TaskInterpretationRejected) as caught:
        admit_interpretation(task, value, intent)
    assert [row["code"] for row in caught.value.findings] == ["task.illustrative_notice_not_an_obligation"]
    value["constraints"] = []
    value["requirements"].append({**value["requirements"][0], "id": "invented",
                                   "clause_ids": ["clause:002"], "statement": statement})
    with pytest.raises(TaskInterpretationRejected) as caught:
        admit_interpretation(task, value, intent)
    assert "task.illustrative_notice_not_an_obligation" in {row["code"] for row in caught.value.findings}


@pytest.mark.parametrize("statement", [
    'Please do not show a notice "Sample data only".',
    'Show a notice "Sample data only" only if the selected entry has no source.',
    'Если данные недоступны, покажи пояснение «Только примеры».',
])
def test_guarded_notice_remains_meaning_to_resolve_not_unconditional_ui(statement):
    intent, task, value = notice_example(statement)
    evidence = inventory(intent["statement"], intent["digest"])
    assert not evidence["atoms"]
    [guarded] = evidence["contextual_notices"]
    assert guarded["reason"] == "display_notice_scope_unresolved"
    with pytest.raises(TaskInterpretationRejected) as caught:
        admit_interpretation(task, value, intent)
    assert [row["code"] for row in caught.value.findings] == ["task.source_obligation_scope_unresolved"]


def test_explicit_same_literal_is_still_owned_by_its_actual_source_clause():
    statement = 'For example, show a notice "Do not use".\nCould you show a notice "Do not use".'
    source = "source:two-notices"
    [direct] = inventory(statement, source)["atoms"]
    assert direct["clause_ids"] == ["clause:002"]
    row = {"kind": "visible_text", "subject": "", "values": ["Do not use"], "clause_ids": direct["clause_ids"]}
    assert interpretation_findings(statement, source, {"constraints": [row]}) == []
    misleading = {**row, "clause_ids": ["clause:001"]}
    assert {item["code"] for item in interpretation_findings(statement, source, {"constraints": [misleading]})} == {
        "task.source_disclosure_unextracted", "task.illustrative_notice_not_an_obligation"}


def test_requesting_an_explicit_example_panel_is_not_an_example_of_a_request():
    statement = 'Show an example warning "Sample data only".'
    [notice] = inventory(statement, "source:explicit-example")["atoms"]
    assert notice["values"] == ["Sample data only"]
    assert interpretation_findings(statement, "source:explicit-example", {"constraints": []})[0]["code"] == (
        "task.source_disclosure_unextracted")


def test_prior_sealed_notice_remains_an_accepted_assertion_not_an_automatic_migration():
    from adaos.services.builder.source_obligations import contract_obligation_findings, effective_constraints

    text = 'Optionally show a notice "Sample data only".'
    old_claim = {"kind": "visible_text", "subject": "", "values": ["Sample data only"], "clause_ids": ["clause:001"]}
    sealed = {"source": {"statement": text, "digest": "source:old-authority"}, "constraints": [old_claim]}
    assert contract_obligation_findings(sealed) == []
    assert effective_constraints(sealed) == [old_claim]


def test_candidate_replay_preserves_a_prior_sealed_display_assertion_but_not_its_missing_realization():
    from adaos.services.builder.task_acceptance import task_acceptance_receipt
    from adaos.services.builder.task_spec import seal

    phrase = 'Optionally show a notice "Sample data only".'
    intent, task, proposal = notice_example(phrase)
    _, basis = admit_interpretation(task, proposal, intent)
    old_claim = {"kind": "visible_text", "subject": "", "values": ["Sample data only"], "clause_ids": ["clause:002"]}
    legacy = seal({**basis, "task_contract": {**basis["task_contract"], "constraints": [old_claim]}},
                  id_key="brief_id", prefix="brief:")
    exact = {"title": {"en": "Directory"}, "views": [
        {"id": "directory", "title": {"en": "Directory — Sample data only"}}]}
    snapshot = copy.deepcopy(legacy)
    assert task_acceptance_receipt(exact, legacy)["static_status"] == "passed"
    missing = {**exact, "views": [{**exact["views"][0], "title": {"en": "Directory"}}]}
    failures = task_acceptance_receipt(missing, legacy)["findings"]
    assert [row["code"] for row in failures] == ["task.disclosure_text_missing"]
    assert legacy == snapshot
    with pytest.raises(TaskInterpretationRejected) as caught:
        admit_interpretation(task, {**proposal, "constraints": [old_claim]}, intent)
    assert [row["code"] for row in caught.value.findings] == ["task.illustrative_notice_not_an_obligation"]


def test_closed_two_stage_intake_passes_illustration_as_context_not_candidate_acceptance(tmp_path, monkeypatch):
    import json
    from jsonschema import Draft202012Validator
    from adaos.services.builder.task_pipeline import prepare_generation_request
    from test_builder_display_authority_delivery import MODE, wire
    from test_builder_task_pipeline import Provider

    sample = 'For example, show a notice "Sample data only".'
    intent, _task, value = notice_example(sample)

    class ClosedNoticeProvider(Provider):
        def wait(self, job_id, **_options):
            self.observations.append(job_id)
            settings = self.submissions[-1][1]["text"]["format"]
            payload = wire(self.proposal)
            Draft202012Validator(settings["schema"]).validate(payload)
            return {"job_id": job_id, "status": "succeeded", "output_text": json.dumps(payload)}

    request = {"output_mode": "semantic_v2", "prototype_brief": {}, "base_request": {},
               "dynamic_request": {"instruction": intent["statement"], "scenario_id": "notice-examples"}}
    metadata = {"builder_task_pipeline": "1", "builder_ai_resource_ref": "ai-resource:personal-chatgpt",
                "prototype_intent": intent}
    monkeypatch.setenv("ADAOS_BUILDER_INTERPRETATION_OUTPUT_MODE", MODE)
    closed = ClosedNoticeProvider(value)

    def run(provider, path):
        return prepare_generation_request(request, metadata=metadata, model="isolated-notice-witness",
            reasoning={"effort": "low"}, provider=provider, journal_dir=path)

    accepted = run(closed, tmp_path / "accepted")
    assert accepted["generation_plan"]["route"] == "two_stage"
    contract = accepted["prototype_brief"]["task_contract"]
    assert len(contract["requirements"]) == 1 and not contract["constraints"] and not contract["facts"]
    assert run(closed, tmp_path / "accepted") == accepted
    assert len(closed.submissions) == 1 and closed.observations == ["same-job"]

    promoted = copy.deepcopy(value)
    promoted["constraints"].append({"kind": "visible_text", "subject": "", "values": ["Sample data only"],
                                    "clause_ids": ["clause:002"]})
    rejected = ClosedNoticeProvider(promoted)
    with pytest.raises(TaskInterpretationRejected) as refused:
        run(rejected, tmp_path / "rejected")
    assert [row["code"] for row in refused.value.findings] == ["task.illustrative_notice_not_an_obligation"]
    assert len(rejected.submissions) == 1 and rejected.observations == ["same-job"]


def test_ambiguous_timestamp_target_is_explicit_not_a_guessed_field():
    statement='Copy C1: created_at 2026-10-29, checked_at 2026-10-30. This is creation date, not verification date.'
    result=inventory(statement,'source:test')
    assert result['unresolved'][0]['reason']=='timestamp_field_target_unresolved'
    assert not any(row['kind']=='field_display_meaning' for row in result['atoms'])


def test_participial_russian_transition_cannot_be_dropped_by_retagging_its_clause():
    intent,task,proposal=prepared()
    lines=intent['statement'].splitlines()
    lines[-1]='Для заявки нужна локальная команда «Resolve», меняющая status open на accepted.'
    intent=capture_intent('\n'.join(lines),project_ref='project:obligations',locale='en')
    task=compile_task_spec(intent,compile_prototype_brief(intent))
    proposal['source_digest']=intent['digest'];proposal['requirements'][-1]['statement']=lines[-1]
    admit_interpretation(task,proposal,intent)
    proposal['transitions']=[];proposal['requirements'][-1]['operation']='inspect'
    with pytest.raises(TaskInterpretationRejected) as caught:admit_interpretation(task,proposal,intent)
    assert any(row['code']=='task.source_transition_relation_unextracted' for row in caught.value.findings)


def test_unproved_transition_order_is_explicitly_unresolved_not_certified_by_literal_presence():
    from adaos.services.builder.source_relations import transition_relation_findings
    row={'requirement_id':'r1','clause_ids':['clause:001'],'command_label':'Resolve','field':'status',
         'from_value':'open','to_value':'accepted','preserve_other_fields':False}
    findings,receipt=transition_relation_findings('Resolve mentions status, accepted and open.','source:scope',[row])
    assert findings[0]['code']=='task.source_transition_scope_unresolved'
    assert not receipt['recognized_slots_consistent']


def test_explicit_link_resource_can_represent_the_same_record_association():
    from adaos.services.builder.task_acceptance import task_candidate_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    source=document(brief)
    source['relationships']=[row for row in source['relationships'] if row['from_resource_ref']!='tickets']
    source['resources'].append({'id':'assignments','fields':[],'records':[{'id':'L1','ticket_ref':'T1','account_ref':'A1'}]})
    source['relationships'] += [{'id':name,'from_resource_ref':'assignments','from_field_ref':field,
        'to_resource_ref':target,'to_field_ref':'id','cardinality':'many_to_one'}
        for name,field,target in [('link-ticket','ticket_ref','tickets'),('link-account','account_ref','accounts')]]
    assert not task_candidate_findings(source,brief)
    source['resources'][-1]['records'][0]['account_ref']='B2'
    assert any(row['code']=='task.record_association_mismatch' for row in task_candidate_findings(source,brief))


def test_new_source_expectations_are_not_hidden_when_reusing_an_old_admitted_brief():
    from adaos.services.builder.source_obligations import contract_obligation_findings
    intent,task,proposal=prepared();_,brief=admit_interpretation(task,proposal,intent)
    assert not contract_obligation_findings(brief['task_contract'],require_derived=True)
    contract=copy.deepcopy(brief['task_contract'])
    contract['constraints']=[row for row in contract['constraints'] if row['kind'] not in {'record_association','field_display_meaning'}]
    assert len(contract_obligation_findings(contract,require_derived=True))==3
