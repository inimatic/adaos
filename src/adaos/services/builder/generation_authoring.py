"""Internal native bridge from an exact paid result to prepared publication.

No caller-supplied semantic/UI artifacts, source writes or provider calls. A
prepared namespace remains invisible until compound canonical Run/head commit.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

from adaos.services.builder_context import digest

from .authoring_scope import verify_frozen_authoring_scope
from .generation_candidates import GenerationCandidates
from .generation_origin import verify_wire_origin
from .generation_outputs import GenerationOutputs
from .generation_runs import wire_run_binding
from .generation_success import complete_generation_success
from .interpretation_runs import InterpretationRunRejected
from .prototype_publications import PrototypePublications
from .task_spec import verify_identity


def _unaccepted_initial_canvas(workflow, scope, head):
    """Recognize the owner's first empty edition without discarding earlier meaning."""
    from .prototype_history import PrototypeHistoryService
    from .prototype_stage import is_initial_canvas

    revision = head.get("head_revision")
    if (scope["object_type"] != "scenario" or revision != "001" or head.get("status") != "working"
            or head.get("stable") or head.get("acceptance")):
        return False
    subject = (scope["object_type"], scope["object_id"])
    history = PrototypeHistoryService(workflow)
    try:
        if history.list(*subject, limit=1)["total"] != 1:
            return False
        initial = history.read(*subject, revision)
        current, current_revision, _ = workflow._prototype_webui_snapshot(*subject)
    except (OSError, ValueError):
        return False
    webui = initial["after_webui"]
    return (webui.get("generated_by") in {"builder_skill", "scenario_default"} and current_revision == revision
            and is_initial_canvas(webui) and is_initial_canvas(current)
            and _canvas_with_localized_title(current) == _canvas_with_localized_title(webui))


def _canvas_with_localized_title(webui):
    """The scaffold retains the title fallback that its live key resolves."""
    value = copy.deepcopy(webui)
    page = value["ui"]["application"]["desktop"]["pageSchema"]
    title = page.get("title_i18n")
    if isinstance(title, str) and isinstance(page.get("title"), str):
        page["title_i18n"] = {"key": title, "fallback": page["title"]}
    return value


def accepted_generation_meaning(workflow, *, journal_dir, baseline, claimed_brief=None):
    """Resolve cumulative meaning from the committed head, never a skill cache.

    An admitted interpretation is not an accepted Prototype. Failed candidates
    remain evidence, not additions to the next accepted requirement ledger.
    """
    from .generation_journals import GenerationJournals
    from .prototype_context import compile_semantic_revision_model_context
    from .workflow import _LOCK
    from .task_spec import seal
    from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock

    directory=Path(journal_dir)
    journals=GenerationJournals(workflow)
    owner=journals.owner_for_directory(directory)
    if journals.resolve(owner['journal_ref']).resolve()!=directory.resolve():
        raise InterpretationRunRejected()
    scope=owner['source_scope']
    with _LOCK:
        verify_frozen_authoring_scope(workflow,scope)
        current=workflow.lifecycle_state(scope['object_type'],scope['object_id'])
        head=current['prototype']
        reference=head.get('publication_ref')
        if not reference:
            if baseline or (head.get('head_revision') is not None
                            and not _unaccepted_initial_canvas(workflow, scope, head)):
                raise InterpretationRunRejected()
            return {'brief':None,'baseline':None,'receipt':None}
        publication=PrototypePublications(workflow.state_dir).load(reference)
        if (publication['seed']['project_ref']!=scope['object_type']+':'+scope['object_id']
                or publication['seed']['revision']!=head['head_revision']):
            raise InterpretationRunRejected()
        brief=publication['brief']
        verify_identity(brief,id_key='brief_id',prefix='brief:')
        document=publication['document']
        if not baseline:
            raise InterpretationRunRejected()
        if baseline.get('schema')=='adaos.builder.semantic_compiler_view.v1':
            if (baseline.get('digest')!=digest(document) or str(baseline.get('revision'))!=head['head_revision']
                    or baseline.get('view_digest')!=digest(baseline.get('document'))):
                raise InterpretationRunRejected()
            clean=compile_semantic_revision_model_context(document,brief,
                source_ref=baseline['source_ref'],revision=head['head_revision'])
        else:
            if digest(baseline)!=digest(document):raise InterpretationRunRejected()
            clean=copy.deepcopy(document)
        receipt=seal({'schema':'adaos.builder.accepted_meaning_basis.v1',
            'source_scope':scope,'publication_ref':reference,'revision':head['head_revision'],
            'brief_digest':brief['digest'],'source_semantic_digest':digest(document),
            'claimed_brief_digest':(claimed_brief or {}).get('digest'),
            'cache_disposition':'matched' if (claimed_brief or {}).get('digest')==brief['digest'] else 'ignored_unaccepted_cache',
            'provider_calls':0},id_key='basis_ref',prefix='meaning-basis:')
    target=directory/('accepted-meaning-'+receipt['basis_ref'].partition(':')[2]+'.json')
    with mutation_lock(directory/'.accepted-meaning.lock',timeout_s=30):
        if target.exists():
            if GenerationOutputs._read(target)!=receipt:raise InterpretationRunRejected()
        else:atomic_write_json(target,receipt)
    return {'brief':copy.deepcopy(brief),'baseline':clean,'receipt':receipt}


def _result_context(journal_dir, request_id, output_ref=None):
    try:
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 4096:
            raise InterpretationRunRejected()
        directory = Path(journal_dir)
        wire = GenerationOutputs._read(
            directory / ("wire-" + digest(request_id)[7:39] + ".json")
        )
        if wire.get("request_id") != request_id:
            raise InterpretationRunRejected()
        origin = verify_wire_origin(directory, wire)
        binding = wire_run_binding(directory, wire, origin)
        if origin is None or binding is None:
            raise InterpretationRunRejected()
        admission = wire["context_admission"]
        ref = admission["generation_plan_ref"]
        if not isinstance(ref, str) or not re.fullmatch(
            r"generation-plan:[a-f0-9]{24}", ref
        ):
            raise InterpretationRunRejected()
        name = (
            "repair-plan-" + ref.partition(":")[2]
            if admission.get("parent_generation_plan_ref")
            else ref.replace(":", "-")
        )
        plan = GenerationOutputs._read(directory / (name + ".json"))["generation_plan"]
        return {
            "journal_dir": directory,
            "wire": wire,
            "origin": origin,
            "binding": binding,
            "plan": plan,
            "output_ref": output_ref,
        }
    except InterpretationRunRejected:
        raise
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise InterpretationRunRejected() from error


def _prepared_result(value, inputs, candidate_ref):
    origin = inputs["origin"]
    return {
        "schema": "adaos.builder.generation_publication_prepared.v1",
        "publication_ref": value["publication_ref"],
        "preparation_ref": value["preparation_id"],
        "candidate_ref": candidate_ref,
        "output_ref": inputs["output_ref"],
        "run_id": inputs["binding"]["run_id"],
        "revision": value["seed"]["revision"],
        "expected_generation": origin["origin_generation"],
        "source_scope": {
            key: origin[key]
            for key in ("project_ref", "object_type", "object_id", "manifest_digest")
        },
        "head_advanced": False,
    }


def retained_generation_result(workflow, inputs, journal_ref):
    """Resolve an existing Core-owned provider response without creating a result."""
    try:
        output_ref = GenerationOutputs(workflow.state_dir).reference(
            journal_dir=inputs['journal_dir'], binding=inputs['binding'], origin=inputs['origin'],
            plan=inputs['plan'], wire=inputs['wire'])
    except FileNotFoundError:
        return None
    return {'journal_ref': journal_ref, 'request_id': inputs['wire']['request_id'],
            'output_ref': output_ref, 'binding_ref': inputs['binding']['binding_id']}


def retained_generation_meaning(workflow, *, journal_dir, project_ref, job_id,
                                request_text, expected_revision):
    """Recover a failed turn's admitted Brief, independently of the accepted UI.

    The current accepted Brief is the baseline meaning, not the failed turn's
    meaning. Reuse its exact retained provider output, when available, under
    the original Run. Neither a skill cache nor today's prompt may substitute.
    """
    from .generation_journals import GenerationJournals
    from .generation_origin import verify_origin
    from .workflow import _LOCK

    directory = Path(journal_dir)
    owner = GenerationJournals(workflow).owner_for_directory(directory)
    if owner['source_scope']['project_ref'] != project_ref:
        raise InterpretationRunRejected()
    paths = list(directory.glob('wire-*.json'))
    if len(paths) > 512:
        raise InterpretationRunRejected()
    wires = [GenerationOutputs._read(path) for path in paths]
    wires = [row for row in wires if row.get('job_id') == job_id]
    if len(wires) != 1:
        raise InterpretationRunRejected()
    inputs = _result_context(directory, wires[0]['request_id'])
    origin = inputs['origin']
    record = GenerationOutputs._read(directory / (origin['generation_plan_ref'].replace(':', '-') + '.json'))
    task, plan, brief = record['task_spec'], record['generation_plan'], record['brief']
    baseline = record.get('baseline')
    verify_identity(task, id_key='task_spec_id', prefix='task:')
    verify_identity(brief, id_key='brief_id', prefix='brief:')
    verify_origin(origin, plan, task=task)
    if (inputs['wire']['job_id'] != job_id or origin['project_ref'] != project_ref
            or task['source']['statement'].strip() != request_text.strip()
            or task['interpretation_status'] != 'admitted'
            or task['brief_ref'] != brief['brief_id']
            or task['brief_digest'] != brief['digest'] or plan['brief_digest'] != brief['digest']
            or (digest(baseline) if baseline is not None else None) != plan.get('baseline_digest')):
        raise InterpretationRunRejected()
    with _LOCK:
        current = workflow.lifecycle_state(origin['object_type'], origin['object_id'])
        if (current['generation'] != origin['origin_generation']
                or (current.get('change') or {}).get('change_id') != origin['change_id']
                or current['prototype'].get('head_revision') != expected_revision):
            raise InterpretationRunRejected()
        basis = accepted_generation_meaning(workflow, journal_dir=directory, baseline=baseline)
        if basis['receipt'] is not None and basis['receipt']['revision'] != expected_revision:
            raise InterpretationRunRejected()
    result = {'schema': 'adaos.builder.retained_generation_meaning.v1', 'status': 'admitted',
        'project_ref': project_ref, 'job_id': job_id, 'base_ref': expected_revision,
        'brief': copy.deepcopy(brief), 'baseline': copy.deepcopy(baseline),
        'generation_plan_ref': plan['generation_plan_id'], 'provider_calls': 0}
    if source := retained_generation_result(workflow, inputs, owner['journal_ref']):
        result['core_generation_result'] = source
    return result


def _completed_preparation(workflow, inputs):
    """Recover only this already accepted current head, never reserve a new Run."""
    origin, binding = inputs["origin"], inputs["binding"]
    current = workflow.lifecycle_state(origin["object_type"], origin["object_id"])
    change = current.get("change") or {}
    if change.get("change_id") != origin["change_id"]:
        record = (current.get("change_portfolio") or {}).get(origin["change_id"]) or {}
        change = record.get("change") or {}
    row = next(
        (row for row in change.get("runs", []) if row["run_id"] == binding["run_id"]),
        None,
    )
    if row is None or row.get("status") != "succeeded":
        return None
    evidence = row.get("evidence_refs", [])
    references = [
        ref
        for ref in evidence
        if re.fullmatch(r"generation-completion:[a-f0-9]{24}", ref)
    ]
    if (
        len(references) != 1
        or inputs["output_ref"] not in evidence
        or binding["binding_id"] not in evidence
        or origin["origin_id"] not in evidence
        or origin["task_spec_ref"] not in row.get("input_refs", [])
        or origin["generation_plan_ref"] not in row.get("input_refs", [])
    ):
        raise InterpretationRunRejected()
    completion = GenerationOutputs._read(
        Path(workflow.state_dir)
        / "builder"
        / "generation_success"
        / (references[0].partition(":")[2] + ".json")
    )
    verify_identity(completion, id_key="completion_id", prefix="generation-completion:")
    publication_ref = completion.get("publication_ref")
    if (
        completion.get("schema") != "adaos.builder.generation_success_completion.v1"
        or completion["completion_id"] != references[0]
        or completion.get("run_id") != binding["run_id"]
        or completion.get("origin_ref") != origin["origin_id"]
        or completion.get("output_ref") != inputs["output_ref"]
        or completion.get("candidate_ref") not in evidence
        or completion.get("measurement_digest") != digest(row.get("execution_metrics"))
        or publication_ref not in row.get("output_refs", [])
        or current["prototype"].get("publication_ref") != publication_ref
    ):
        raise InterpretationRunRejected()
    GenerationOutputs(workflow.state_dir).load(**inputs)
    value = PrototypePublications(workflow.state_dir).load(publication_ref)
    if (
        value["seed"].get("compiler_digest") != completion.get("compiler_digest")
        or value["seed"]["project_ref"]
        != origin["object_type"] + ":" + origin["object_id"]
        or value["seed"]["change_id"] != origin["change_id"]
        or value["seed"]["revision"] != completion.get("revision")
        or value["preparation_id"] != completion.get("preparation_ref")
    ):
        raise InterpretationRunRejected()
    return _prepared_result(value, inputs, completion["candidate_ref"])


def prepare_generation_publication(workflow, *, journal_dir, request_id, output_ref):
    """Derive the next revision from Core, never advance mirrors/current.txt."""
    from .prototype_data_owners import assert_no_unmigrated_project_data
    from .workflow import _LOCK

    inputs = _result_context(journal_dir, request_id, output_ref)
    with _LOCK:
        completed = _completed_preparation(workflow, inputs)
        if completed is not None:
            return completed
    candidate = GenerationCandidates(workflow.state_dir).compile(**inputs)
    origin = inputs["origin"]
    scope = {
        key: origin[key]
        for key in ("project_ref", "object_type", "object_id", "manifest_digest")
    }
    with _LOCK:
        verify_frozen_authoring_scope(workflow, scope)
        current = workflow.lifecycle_state(origin["object_type"], origin["object_id"])
        if (
            origin["object_type"] != "scenario"
            or current["archived"]
            or current["generation"] != origin["origin_generation"]
            or (current.get("change") or {}).get("change_id") != origin["change_id"]
            or not current["capabilities"]["can_edit_prototype"]
        ):
            raise InterpretationRunRejected()
        reserved = workflow.record_generation_preparation(
            inputs["binding"], origin=origin, plan=inputs["plan"], existing_only=True
        )
        if not reserved.get("ok"):
            raise InterpretationRunRejected()
        head = current["prototype"]
        base = head.get("head_revision")
        if base is not None and (
            not isinstance(base, str) or not re.fullmatch(r"[0-9]{3,6}", base)
        ):
            raise InterpretationRunRejected()
        if (
            scope["project_ref"].startswith("project:")
            and head.get("publication_ref") is None
        ):
            assert_no_unmigrated_project_data(workflow.state_dir, scope["project_ref"])
        parent = GenerationOutputs._read(
            Path(journal_dir)
            / (origin["generation_plan_ref"].replace(":", "-") + ".json")
        )
        brief = parent["brief"]
        if brief.get("digest") != candidate["brief_digest"]:
            raise InterpretationRunRejected()
        store = PrototypePublications(workflow.state_dir)
        value = store.prepare(
            candidate["semantic_document"],
            project_ref=origin["object_type"] + ":" + origin["object_id"],
            change_id=origin["change_id"],
            revision=f"{int(base or '0') + 1:03d}",
            base_revision=base,
            previous_publication_ref=head.get("publication_ref"),
            brief=brief,
            source_scope=scope,
            compiler_digest=candidate["compiler_digest"],
        )
    store.materialize(value["publication_ref"])
    return _prepared_result(value, inputs, candidate["candidate_id"])


def commit_generation_publication(
    workflow, *, journal_dir, request_id, output_ref, publication_ref
):
    inputs = _result_context(journal_dir, request_id, output_ref)
    return complete_generation_success(
        workflow, **inputs, publication_ref=publication_ref
    )


def finish_generation_failure(
    workflow, *, journal_dir, request_id, outcome, cause_ref=None
):
    """Finish only a provable terminal failure; unknown outcomes remain pending."""
    from .generation_runs import GenerationRuns

    inputs = _result_context(journal_dir, request_id)
    return GenerationRuns(workflow).finish_failure(
        inputs["binding"],
        inputs["origin"],
        inputs["plan"],
        journal_dir=journal_dir,
        outcome=outcome,
        cause_ref=cause_ref or "llm_job:" + inputs["wire"]["job_id"],
    )


def generation_publication_projection(workflow, *, publication_ref):
    """Read exact committed artifacts, never promote an orphan preparation."""
    from .workflow import _LOCK

    store = PrototypePublications(workflow.state_dir)
    index = store.index(publication_ref)
    owner = index["seed"]["project_ref"]
    kind, _, identity = owner.partition(":")
    if kind != "scenario":
        raise InterpretationRunRejected()
    with _LOCK:
        current = workflow.lifecycle_state(kind, identity)["prototype"]
        head = current.get("publication_ref")
        if head is None or publication_ref not in {
            row["publication_ref"] for row in store.lineage(head, project_ref=owner)
        }:
            raise InterpretationRunRejected()
        value = store.load(publication_ref)
        return copy.deepcopy(
            {
                "schema": "adaos.builder.generation_publication_projection.v1",
                "publication_ref": publication_ref,
                "project_ref": owner,
                "source_scope": value["seed"].get("source_scope"),
                "revision": value["seed"]["revision"],
                "is_current": head == publication_ref,
                "prototype_stage": "alpha",
                "webui": value["compiled"]["webui"],
                "webui_digest": value["webui_digest"],
                "semantic_document": value["document"],
                "semantic_digest": value["compiled"]["semantic_digest"],
                "prototype_brief": value["brief"],
                "locale_dictionaries": value["compiled"].get("locale_dictionaries", {}),
            }
        )
