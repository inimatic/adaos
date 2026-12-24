"""Stable SDK façade for executable Builder prototypes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

_COMPATIBILITY_PORT: Any = None
_WORKSPACE_PORT: Any = None
_PERSONAL_PORT: Any = None


def history(object_type: str, object_id: str, *, limit: int = 50,
            cursor: str | None = None) -> dict[str, Any]:
    """Read paginated revision metadata; missing snapshots remain explicit."""
    from adaos.services.builder.prototype_history import PrototypeHistoryService
    from adaos.sdk.builder.workflow import _service
    return PrototypeHistoryService(_service()).list(object_type, object_id, limit=limit, cursor=cursor)


def prepare_generation_journal(*, project_ref: str) -> dict[str, Any]:
    """Freeze a Core-owned journal location; do not import legacy DEV journals."""
    from adaos.sdk import access
    from adaos.sdk.builder.workflow import _service
    from adaos.services.builder.generation_journals import GenerationJournals

    access.require('applications.develop')
    return GenerationJournals(_service()).prepare(project_ref)


def generation_journal_dir(journal_ref: str):
    """Resolve an existing frozen journal without rebinding current selection."""
    from adaos.sdk import access
    from adaos.sdk.builder.workflow import _service
    from adaos.services.builder.generation_journals import GenerationJournals

    access.require('applications.develop')
    return GenerationJournals(_service()).resolve(journal_ref)


def retain_revision(object_type: str, object_id: str, revision: str) -> dict[str, Any]:
    """Explicitly retain an existing revision outside disposable DEV sources."""
    from adaos.services.builder.prototype_history import PrototypeHistoryService
    from adaos.sdk.builder.workflow import _service
    return PrototypeHistoryService(_service()).retain(object_type, object_id, revision)


def read_revision(object_type: str, object_id: str, revision: str) -> dict[str, Any]:
    """Read a retained or legacy snapshot without switching current revision."""
    from adaos.services.builder.prototype_history import PrototypeHistoryService
    from adaos.sdk.builder.workflow import _service
    return PrototypeHistoryService(_service()).read(object_type, object_id, revision)


def prepare_generation_publication(*, journal_dir, request_id: str, output_ref: str) -> dict[str, Any]:
    """Prepare an opted-in v1 result without changing accepted UI/source files."""
    from adaos.sdk import access
    from adaos.sdk.builder.workflow import _service
    from adaos.services.builder.generation_authoring import prepare_generation_publication as prepare

    access.require('applications.develop')
    return prepare(_service(), journal_dir=journal_dir, request_id=request_id, output_ref=output_ref)


def commit_generation_publication(*, journal_dir, request_id: str, output_ref: str,
                                  publication_ref: str) -> dict[str, Any]:
    """Commit one prepared v1 publication with its original Run, not a legacy revision."""
    from adaos.sdk import access
    from adaos.sdk.builder.workflow import _service
    from adaos.services.builder.generation_authoring import commit_generation_publication as commit

    access.require('applications.develop')
    return commit(_service(), journal_dir=journal_dir, request_id=request_id,
        output_ref=output_ref, publication_ref=publication_ref)


def finish_generation_failure(*, journal_dir, request_id: str, outcome: str,
                              cause_ref: str | None = None) -> dict[str, Any]:
    """Close only a retained failed/cancelled result, without changing the UI."""
    from adaos.sdk import access
    from adaos.sdk.builder.workflow import _service
    from adaos.services.builder.generation_authoring import (
        finish_generation_failure as finish,
    )

    access.require('applications.develop')
    return finish(_service(), journal_dir=journal_dir, request_id=request_id,
        outcome=outcome, cause_ref=cause_ref)


def generation_publication_projection(*, publication_ref: str) -> dict[str, Any]:
    """Read canonical accepted UI/meaning for delivery without source recompile."""
    from adaos.sdk.core.authoring import _require_authoring_access
    from adaos.sdk.builder.workflow import _service
    from adaos.services.builder.generation_authoring import (
        generation_publication_projection as project,
    )

    _require_authoring_access(effect="observe")
    return project(_service(), publication_ref=publication_ref)


def resolve_generation_candidate(*, journal_dir, request_id: str, output_ref: str) -> dict[str, Any]:
    """Replay protected output and bounded repairs, without publishing or inference."""
    from adaos.sdk import access
    from adaos.sdk.builder.workflow import _service
    from adaos.services.builder.generation_authoring import _result_context
    from adaos.services.builder.generation_candidate_sources import GenerationCandidateSources

    access.require('applications.develop')
    inputs = _result_context(journal_dir, request_id, output_ref)
    return GenerationCandidateSources(_service().state_dir).resolve(**inputs)


def generation_profile_metadata(name: str | None) -> dict[str, Any]:
    """Resolve only an explicitly selected qualification profile; no model change."""
    from adaos.services.builder.generation_profiles import profile_metadata
    return profile_metadata(name)


def configure_generation_profile(kind: str, object_id: str, *, profile: str) -> dict[str, Any]:
    """Persist a bounded DEV profile without changing the selected AI connection."""
    from adaos.sdk import access
    from adaos.sdk.developer import prompt_context

    access.require('applications.develop')
    metadata = generation_profile_metadata(profile)
    prompt_context.set_preferences(kind, object_id, prototype_generation_profile=profile)
    return {'ok': True, 'object_type': kind, 'object_id': object_id,
            'profile': profile, 'metadata': metadata}


def recover_evidenced_revision(
    object_type: str,
    object_id: str,
    source_snapshot: Mapping[str, Any],
    acceptance_id: str,
) -> dict[str, Any]:
    """Maintenance recovery from a verified snapshot and durable acceptance."""
    from adaos.services.builder.prototype_history import PrototypeHistoryService
    from adaos.sdk.builder.workflow import _service
    return PrototypeHistoryService(_service()).recover_evidenced_acceptance(
        object_type, object_id, source_snapshot, acceptance_id)


def _compatibility_execution_port():
    global _COMPATIBILITY_PORT
    from adaos.adapters.builder.legacy_dev_skill import (
        LegacyDevSkillPrototypeExecution,
    )

    if _COMPATIBILITY_PORT is None:
        _COMPATIBILITY_PORT = LegacyDevSkillPrototypeExecution()
    return _COMPATIBILITY_PORT


def personal_provider_jobs(metadata: Mapping[str, Any]):
    """Foreground-only Core AI transport for a frozen personal selection.

    Does not enable Automation, hosted tools, paid fallback, or provider retries.
    Job observation can outlive a foreground tool invocation.
    """
    from adaos.services.builder.personal_prototype import PersonalBuilderJobs
    return PersonalBuilderJobs(metadata)


def provider_jobs(metadata: Mapping[str, Any], *, journal_dir=None):
    """Select the pinned native transport and bind its admitted generation plan."""
    from adaos.services.builder.provider_jobs import provider_jobs as select
    return select(metadata, journal_dir=journal_dir,
        run_observer_factory=_generation_run_observer)


def _generation_workflow():
    """Freeze authoring paths only; provider transport keeps invoking Trial."""
    from adaos.sdk import access
    from adaos.sdk.core.authoring import development_context
    from adaos.sdk.builder.workflow import _service

    with development_context('builder.prototype.generation_observation'):
        access.require('applications.develop')
        return _service()


def _generation_run_observer():
    from adaos.services.builder.generation_runs import GenerationRuns

    return GenerationRuns(_generation_workflow())


def model_reasoning(model: str | None, effort: str = 'low'):
    """Validate explicit reasoning effort against the reviewed model family."""
    from adaos.services.builder.model_controls import reasoning_for_model
    return reasoning_for_model(model, effort)


def model_supports_sampling(model: str | None) -> bool:
    from adaos.services.builder.model_controls import supports_sampling
    return supports_sampling(model)


def submit_request(
    statement: str,
    *,
    webspace_id: str,
    locale: str = "en",
    conversation_context: Mapping[str, Any] | None = None,
    interface_context: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    source_kind: Literal["chat", "api", "e2e", "unknown"] = "api",
    expected_ui_revision: str | None = None,
    auto_apply: bool = True,
    timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Submit one Prototype turn through the public SDK contract.

    For a chat edit addressing a scenario and retained revision, the
    returned sdk.decision_outcome carries the confirmed owner revision
    (receipt_ref), the admitted job (attempt_id), or an input_required reason.
    The current execution port is named in the receipt and remains a
    compatibility backend until generation ownership moves fully into Core.
    """

    from adaos.services.builder.prototype_requests import _apply_design_basis, submit_request as submit

    global _WORKSPACE_PORT, _PERSONAL_PORT
    # Scope this cutover to the admitted semantic proposer. General generation
    # retains its explicitly named compatibility backend until separately qualified.
    mode = (metadata or {}).get("builder_semantic_edit_mode")
    if (metadata or {}).get('builder_ai_resource_ref') and mode not in {None, 'full_candidate', 'bounded_ops', 'full_document', 'option_set'}:
        raise ValueError('Personal ChatGPT supports foreground Prototype only; no Root or Automation fallback')
    selected = (metadata or {}).get('builder_selected_target') or {}
    from adaos.sdk.builder.semantic_ui import recognizes_request
    managed_edit = (isinstance(selected, Mapping) and selected.get('object_type') in {'scenario', 'project'}
                    and (source_kind == 'chat' or recognizes_request(statement)))
    if (metadata or {}).get('builder_ai_resource_ref'):
        from adaos.adapters.builder.legacy_dev_skill import PersonalChatGPTPrototypeExecution
        if _PERSONAL_PORT is None:
            _PERSONAL_PORT = PersonalChatGPTPrototypeExecution()
        port = _PERSONAL_PORT
    elif mode in {"bounded_ops", "full_document", "option_set"} or managed_edit:
        from adaos.adapters.builder.legacy_dev_skill import WorkspaceSkillPrototypeExecution
        if _WORKSPACE_PORT is None:
            _WORKSPACE_PORT = WorkspaceSkillPrototypeExecution()
        port = _WORKSPACE_PORT
    else:
        port = _compatibility_execution_port()
    return submit(
        port,
        statement,
        webspace_id=webspace_id,
        locale=locale,
        conversation_context=conversation_context,
        interface_context=interface_context,
        metadata=metadata,
        source_kind=source_kind,
        expected_ui_revision=expected_ui_revision,
        auto_apply=auto_apply,
        timeout_seconds=timeout_seconds,
        reviewed_context=_apply_design_basis,
    )


def candidate_status(
    session_id: str,
    *,
    webspace_id: str,
    timeout_seconds: float = 30.0,
    execution_adapter: str | None = None,
) -> dict[str, Any]:
    """Read a Prototype session using the adapter in its submission receipt.

    Existing callers without a receipt retain their compatibility route.
    Explicit installed observations never fall back to mutable DEV.
    """

    from adaos.services.builder.prototype_requests import candidate_status as status
    from adaos.services.agent_context import get_ctx
    from adaos.adapters.builder.legacy_dev_skill import (
        WorkspaceSkillPrototypeExecution, PersonalChatGPTPrototypeExecution,
    )

    global _WORKSPACE_PORT, _PERSONAL_PORT
    sealed = getattr(get_ctx(), "authority_context", None) is not None
    if execution_adapter not in {
        None, "legacy_dev_skill.v1", "workspace_skill.v1", "personal_chatgpt_prototype.v1",
    }:
        raise ValueError("Unknown Prototype execution adapter")
    if sealed and execution_adapter == "legacy_dev_skill.v1":
        raise ValueError("Sealed Prototype sessions cannot be observed through mutable DEV")
    if execution_adapter == "personal_chatgpt_prototype.v1":
        if _PERSONAL_PORT is None:
            _PERSONAL_PORT = PersonalChatGPTPrototypeExecution()
        port = _PERSONAL_PORT
    elif sealed or execution_adapter == "workspace_skill.v1":
        if _WORKSPACE_PORT is None:
            _WORKSPACE_PORT = WorkspaceSkillPrototypeExecution()
        port = _WORKSPACE_PORT
    else:
        port = _compatibility_execution_port()
    return status(
        port,
        session_id,
        webspace_id=webspace_id,
        timeout_seconds=timeout_seconds,
    )


def add_reference(*, project_ref: str, name: str, media_type: str, text: str,
                  selected_variant: str | None = None, source_reference: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Retain an explicit text, HTML, or inline PNG design reference."""
    from adaos.sdk import access
    access.require('applications.develop')
    access.require('workspace.write')
    from adaos.services.builder.reference_artifacts import BuilderReferenceArtifacts
    return BuilderReferenceArtifacts().add(project_ref=project_ref, name=name, media_type=media_type,
                                          text=text, selected_variant=selected_variant, source_reference=source_reference)


def retain_application_basis(project_id: str, *, source_project_id: str) -> dict[str, Any]:
    """Reference an existing application's exact DEV presentation from a design draft."""
    import json

    from adaos.sdk import access
    from adaos.sdk.developer import compositions, projects, prompt_context
    from adaos.services.builder.reference_artifacts import MAX_FILE_BYTES
    from adaos.services.builder_context import digest
    from .applications import _application_for_project, _local_subnet_ref

    access.require("applications.develop")
    access.require("workspace.read")
    access.require("workspace.write")
    target = compositions.get(project_id)
    if source_project_id == project_id or not any(
        row["ref"] == f"scenario:{project_id}" and row.get("role") == "primary"
        for row in target["components"]["owned"]
    ):
        raise ValueError("Create a separate desktop application for the Prototype study")
    application = _application_for_project(source_project_id)
    if application is None or application.publisher_ref != _local_subnet_ref() or application.lifecycle != "active":
        raise PermissionError("The local publisher cannot use this application as a design basis")
    source_ref = f"project:{source_project_id}"
    retained = prompt_context.get("scenario", project_id).get("prototype_basis")
    if retained is not None:
        if retained["project_ref"] != source_ref:
            raise ValueError("This application has a different Prototype basis")
        return retained
    if _application_for_project(project_id) is not None:
        raise ValueError("Choose a new application ID for the Prototype study")
    source = compositions.get(source_project_id)
    primary = next((row["ref"] for row in source["components"]["owned"] if row.get("role") == "primary"), "")
    kind, _, scenario_id = primary.partition(":")
    if kind != "scenario":
        raise ValueError("The source application must have a desktop presentation")
    manifest = projects.describe(kind, scenario_id)
    path = (manifest.get("ui") or {}).get("manifest") or "webui.json"
    file = projects.read_file(kind, scenario_id, path, max_bytes=MAX_FILE_BYTES)
    if file["truncated"]:
        raise ValueError("The source presentation exceeds the Builder reference limit")
    webui = json.loads(file["content"].lstrip("\ufeff"))
    basis = {
        "project_ref": source_ref,
        "presentation_ref": primary,
        "presentation_version": manifest.get("version"),
        "presentation_digest": digest(webui),
    }
    receipt = add_reference(
        project_ref=f"scenario:{project_id}", name="application-design-basis.json",
        media_type="application/json", text=json.dumps({
            **basis,
            "title": source["catalog"]["title"],
            "description": source["catalog"].get("description"),
            "purpose": "Preserve the user's tasks during interface redesign. Existing composition is free to change. "
                       "Runtime bindings describe existing behavior and grant no authority to execute it in this Prototype.",
            "webui": webui,
        }, ensure_ascii=False, separators=(",", ":")),
    )
    return prompt_context._retain_prototype_basis(project_id, {**basis, "reference": receipt})


def design_reference_task(scenario_id: str, *, statement: str, locale: str = 'en') -> dict[str, Any]:
    """Export a design task for the owner's current, exact Prototype."""
    from adaos.sdk import access
    from adaos.sdk.core.authoring import _require_authoring_access
    from adaos.services.builder.design_handoff import retain_task

    _require_authoring_access(effect='mutate')
    access.require('applications.develop')
    access.require('workspace.read')
    access.require('workspace.write')
    state = _generation_workflow().describe('scenario', scenario_id, include_inspection=False)
    return retain_task(state, statement=statement, locale=locale)


def design_history_reference(scenario_id: str, *, explicit_references: list[Mapping[str, Any]] | None = None,
                             expected_revision: str | None = None,
                             expected_webui_digest: str | None = None) -> dict[str, Any] | None:
    """Retain the selected application's source and available history for a design pass."""
    import json

    from adaos.sdk import access
    from adaos.sdk.core.authoring import _require_authoring_access
    from adaos.services.builder.reference_artifacts import MAX_FILE_BYTES, MAX_REFERENCE_COUNT, MAX_TOTAL_BYTES
    from adaos.services.builder.ui_studio import BuilderUIStudioService, compact_webui_inventory
    from adaos.services.builder_context import digest

    _require_authoring_access(effect='mutate')
    access.require('applications.develop')
    access.require('workspace.read')
    access.require('workspace.write')
    project_ref = f'scenario:{scenario_id}'
    references = reference_context(project_ref=project_ref, receipts=explicit_references) if explicit_references else []
    limit = min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - sum(row['receipt']['content_bytes'] for row in references))
    if len(explicit_references or ()) >= MAX_REFERENCE_COUNT or limit < 1024:
        return None
    studio = BuilderUIStudioService.from_context()
    _, _, webui, revision = studio._base(project_ref)
    if expected_webui_digest is not None:
        from adaos.services.resources.prototype import prototype_webui_digest
        if revision != expected_revision or prototype_webui_digest(webui) != expected_webui_digest:
            raise ValueError("The reviewed working presentation changed before Prototype generation")
    state = _generation_workflow().lifecycle_state('scenario', scenario_id)
    revisions = history('scenario', scenario_id, limit=8)
    style = studio.latest(project_ref).get('approved_projection') or {}
    change_history = [record['change'] for record in (state.get('change_portfolio') or {}).values() if record.get('change')]
    recent_changes = sorted(change_history, key=lambda change: change.get('updated_at') or '', reverse=True)[:4]
    value = {
        'project_ref': project_ref,
        'base_revision': revision,
        'presentation_digest': digest(webui),
        'purpose': 'Use the current application for existing tasks. Read history for earlier decisions and preserve those still applicable.',
        'prototype_revisions': [{key: row.get(key) for key in ('revision', 'availability', 'webui_digest', 'publication_ref')}
                                for row in revisions['items']],
        'prototype_revision_count': revisions['total'],
        'recent_workflow': [{key: item[key] for key in ('action', 'reason') if isinstance(item.get(key), str)}
                            for item in (state.get('history') or [])[-8:]],
        'recent_changes': [{key: row.get(key) for key in ('change_id', 'status', 'request')} for row in recent_changes],
        'approved_projection': {key: style[key] for key in ('revision', 'webui_digest', 'style') if key in style},
        'webui': webui,
    }
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if len(text.encode('utf-8')) > limit:
        del value['webui']
        value['webui_inventory'] = compact_webui_inventory(webui)
        text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if len(text.encode('utf-8')) > limit:
        return None
    return add_reference(project_ref=project_ref, name='application-design-history.json',
                         media_type='application/json', text=text)


def validate_design_handoff(scenario_id: str, *, task: Mapping[str, Any],
                            reference: Mapping[str, Any]) -> dict[str, Any]:
    """Check the exact task base and retained project design before execution."""
    from adaos.sdk import access
    from adaos.services.builder.design_handoff import resolve_task

    access.require('workspace.read')
    state = _generation_workflow().describe('scenario', scenario_id, include_inspection=False)
    verified = resolve_task(task, state)
    result = reference_context(project_ref=verified['project_ref'], receipts=[reference])
    return {**verified, 'reference': result[0]['receipt']}


def reference_context(*, project_ref: str, receipts: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Verify exact project ownership and content before adding model input."""
    from adaos.sdk import access
    from adaos.sdk.core.authoring import _require_authoring_access
    _require_authoring_access(effect="observe")
    access.require('workspace.read')
    from adaos.services.builder.reference_artifacts import BuilderReferenceArtifacts
    return BuilderReferenceArtifacts().resolve(project_ref=project_ref, receipts=receipts)


def reference_model_inputs(artifacts: list[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    from adaos.services.builder.reference_artifacts import model_reference_inputs

    return model_reference_inputs(artifacts)


def model_context(brief: Mapping[str, Any], *, compact: bool = False) -> dict[str, Any]:
    """Return the bounded generation-stage view of a full Prototype Brief."""

    from adaos.services.builder.prototype_context import (
        compile_prototype_model_context,
    )

    return compile_prototype_model_context(brief, compact=compact)


def prepare_generation_request(request: Mapping[str, Any], **options) -> dict[str, Any]:
    """Admit Core-owned interpretation before a native candidate request."""
    from adaos.services.builder.task_pipeline import prepare_generation_request as prepare
    owner = []
    def workflow():
        if not owner:
            owner.append(_generation_workflow())
        return owner[0]
    metadata=options.get('metadata') or {}
    baseline=(request.get('dynamic_request') or {}).get('current_semantic')
    if (metadata.get('builder_generation_run_protocol')=='v1'
            and metadata.get('builder_semantic_context_mode')!='replace'
            and (baseline or options.get('previous_brief'))):
        import copy
        from adaos.services.builder.generation_authoring import accepted_generation_meaning
        basis=accepted_generation_meaning(workflow(),journal_dir=options['journal_dir'],
            baseline=baseline,claimed_brief=options.get('previous_brief'))
        options['previous_brief']=basis['brief']
        request=copy.deepcopy(dict(request))
        for key in ('dynamic_request','base_request'):
            if 'current_semantic' in request.get(key,{}):request[key]['current_semantic']=basis['baseline']
    if 'run_observer' not in options:
        from adaos.services.builder.interpretation_runs import InterpretationRuns
        options['run_observer'] = InterpretationRuns(workflow_factory=workflow)
    if 'generation_run_observer' not in options:
        from adaos.services.builder.generation_runs import GenerationRuns
        options['generation_run_observer'] = GenerationRuns(workflow_factory=workflow)
    return prepare(request, **options)


def admit_task_source(instruction: str, *, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Capture and validate the one source shared by discovery and generation."""
    from adaos.services.builder.task_pipeline import admit_task_source as admit
    return admit(instruction, metadata=metadata)


def task_admission_failure(error: Exception, *, locale: str = 'en') -> dict[str, Any] | None:
    """Project typed interpretation refusal without an unhandled chat failure."""
    from adaos.services.builder.task_interpretation import TaskInterpretationRejected
    if not isinstance(error, TaskInterpretationRejected):
        return None
    from adaos.services.builder.task_pipeline import TaskInterpretationProviderFailed
    from adaos.services.builder.interpretation_runs import InterpretationRunRejected
    if isinstance(error, InterpretationRunRejected):
        from adaos.services.builder.task_diagnostics import execution_evidence_failure_text
        return {'ok':False,'status':'blocked','error':'prototype_execution_evidence_unavailable',
            'detail':execution_evidence_failure_text(locale=locale),'findings':error.findings,
            'next_action':'restore_execution_evidence','candidate_created':False,'paid_candidate_generation':False}
    if isinstance(error, TaskInterpretationProviderFailed):
        from adaos.services.builder.task_diagnostics import interpretation_provider_failure_text
        kind = (error.provider_rejection or {}).get('kind')
        actions = {'schema':'repair_provider_contract', 'model':'select_available_model',
            'authentication':'reconnect_account', 'account_scope':'reconnect_account',
            'quota':'check_provider_allowance', 'tools':'repair_tool_contract',
            'reasoning':'check_reasoning_support', 'access':'check_provider_access',
            'provider_unavailable':'check_provider_availability'}
        return {'ok':False, 'status':'cancelled' if error.provider_status=='cancelled' else 'blocked', 'error':'prototype_task_provider_failed',
            'detail':interpretation_provider_failure_text(error.provider_rejection, locale=locale,status=error.provider_status),
            'findings':error.findings, 'next_action':'submit_new_turn_if_needed' if error.provider_status=='cancelled' else actions.get(kind, 'inspect_provider_attempt'),
            'interpretation_job_id':error.job_id, 'provider_status':error.provider_status,
            'provider_rejection':error.provider_rejection,
            'candidate_created':False, 'paid_candidate_generation':False}
    from adaos.services.builder.task_diagnostics import interpretation_refusal_text,interpretation_refusal_kind
    summary = interpretation_refusal_text({'error': 'prototype_task_interpretation_rejected', 'findings': error.findings}, locale=locale)
    action={'source':'select_matching_scope','context':'repair_context_contract','capability':'resolve_capability_gap',
            'source_semantics':'resolve_source_semantics',
            'clarification':'answer_material_questions','interpretation':'correct_interpretation',
            'unknown':'inspect_admission'}[interpretation_refusal_kind(error.findings)]
    return {'ok': False, 'status': 'blocked', 'error': 'prototype_task_interpretation_rejected',
            'detail': summary, 'findings': error.findings,
            'next_action': action,
            **({'questions': list(error.questions)} if error.questions else {}),
            'candidate_created': False, 'paid_candidate_generation': False}


def prepare_repair_context(**options) -> dict[str, Any] | None:
    """Recover the original wire admission and issue a bounded repair plan."""
    from adaos.services.builder.repair_context import prepare_repair_context as prepare
    if 'generation_run_observer' not in options:
        from adaos.services.builder.generation_runs import GenerationRuns
        options['generation_run_observer'] = GenerationRuns(workflow_factory=_generation_workflow)
    return prepare(**options)


def replay_base_ref(*, project_ref, artifact_root, revision=None) -> str:
    """Identify a real revision or the exact unaccepted initial source base."""
    from adaos.services.builder.prototype_recovery import replay_base_ref as identify
    return identify(project_ref=project_ref,artifact_root=artifact_root,revision=revision)


def prepare_initial_replay(*, project_ref, artifact_root, journal_dir, job_id,
                           request_text, expected_base_ref) -> dict[str, Any] | None:
    """Recover only retained Core meaning and acknowledged original input."""
    from adaos.services.builder.prototype_recovery import prepare_initial_replay as prepare
    return prepare(project_ref=project_ref,artifact_root=artifact_root,journal_dir=journal_dir,workflow=_generation_workflow(),
        job_id=job_id,request_text=request_text,expected_base_ref=expected_base_ref)


def retained_generation_meaning(*, project_ref, journal_dir, job_id, request_text, expected_revision):
    """Read the exact admitted meaning of a retained failed generation turn."""
    from adaos.services.builder.generation_authoring import retained_generation_meaning as read
    return read(_generation_workflow(), project_ref=project_ref, journal_dir=journal_dir, job_id=job_id,
        request_text=request_text, expected_revision=expected_revision)


def semantic_revision_context(
    document: Mapping[str, Any],
    brief: Mapping[str, Any],
    *,
    source_ref: str,
    revision: Any,
) -> dict[str, Any]:
    """Return a digest-addressed compact view of an existing semantic revision."""

    from adaos.services.builder.prototype_context import (
        compile_semantic_revision_model_context,
    )

    return compile_semantic_revision_model_context(
        document, brief, source_ref=source_ref, revision=revision
    )


def output_locales(instruction: str, *, locale: str, existing: list[str] = (),
                   brief: Mapping[str, Any] | None = None) -> tuple[str, ...]:
    from adaos.services.builder.prototype_context import prototype_output_locales
    return prototype_output_locales(instruction, locale=locale, existing=existing, brief=brief)


def merge_briefs(*briefs: Mapping[str, Any]) -> dict[str, Any]:
    """Merge accepted turn Briefs into a cumulative project contract."""

    from adaos.services.builder_intent import merge_prototype_briefs

    return merge_prototype_briefs(*briefs)


def compile_semantic(
    document: Mapping[str, Any],
    *,
    brief: Mapping[str, Any] | None = None,
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
) -> dict[str, Any]:
    """Compile a semantic Prototype document into canonical runtime artifacts."""

    from adaos.services.builder.semantic_prototype import compile_semantic_prototype

    return compile_semantic_prototype(
        document,
        brief=brief,
        project_ref=project_ref,
        **({"runtime_scope_ref": runtime_scope_ref} if runtime_scope_ref is not None else {}),
    )


def compile_semantic_candidate(
    candidate: Mapping[str, Any],
    *,
    brief: Mapping[str, Any],
    project_ref: str | None = None,
    runtime_scope_ref: str | None = None,
    previous: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a strict model candidate into canonical runtime artifacts."""

    from adaos.services.builder.semantic_prototype import (
        compile_semantic_prototype_candidate,
    )

    compiled = compile_semantic_prototype_candidate(
        candidate,
        brief=brief,
        project_ref=project_ref,
        **({"runtime_scope_ref": runtime_scope_ref} if runtime_scope_ref is not None else {}),
        **({'previous':previous} if previous is not None else {}),
    )
    if previous is not None:
        from adaos.services.builder.task_preservation import fixture_revision_findings
        from adaos.services.builder.semantic_revision import SemanticRevisionError
        findings, scope = fixture_revision_findings(previous, compiled['semantic_document'], brief)
        if (previous.get('schema') == 'adaos.builder.semantic_compiler_view.v1'
                and str(previous.get('source_ref') or '').startswith('prototype-publication:')):
            from adaos.services.builder.prototype_additive_evolution import schema_findings
            findings.extend(schema_findings(previous['document'], compiled['semantic_document']))
        if findings:
            raise SemanticRevisionError(findings)
        if scope:
            compiled['preservation_receipt'] = {'schema': 'adaos.builder.fixture_preservation_receipt.v1',
                'status': 'passed', 'write_scope': scope,
                'candidate_digest': compiled['semantic_digest'], 'model_certified': False}
        reconciled = reconcile_semantic_revision(
            previous, compiled["semantic_document"], brief=brief
        )
        if reconciled["normalizations"]:
            preserved = compile_semantic(
                reconciled["semantic_document"],
                brief=brief,
                project_ref=project_ref,
                **(
                    {"runtime_scope_ref": runtime_scope_ref}
                    if runtime_scope_ref is not None
                    else {}
                ),
            )
            compiled = {
                **compiled,
                **preserved,
                "semantic_document": reconciled["semantic_document"],
                "normalizations": [
                    *compiled.get("normalizations", []),
                    *reconciled["normalizations"],
                ],
            }
    return compiled


def verify_semantic_source(document: Mapping[str, Any], webui: Mapping[str, Any], *, project_ref: str) -> dict[str, Any]:
    """Verify effective UI before constructing a semantic follow-up context."""
    from adaos.sdk.core.authoring import _authoring_context
    from adaos.services.builder.semantic_graph import verify_baseline

    with _authoring_context("builder.prototype.verify_semantic_source", effect="observe"):
        result = verify_baseline(document, webui, project_ref=project_ref)
    return {"semantic_digest": result["semantic_digest"], "primary_locale": result["primary_locale"]}


def reconcile_semantic_revision(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    brief: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply deterministic preservation invariants to an incremental revision."""

    from adaos.services.builder.semantic_revision import (
        reconcile_semantic_revision as reconcile,
    )

    return reconcile(previous, current, brief=brief)


def expand_requirement_aliases(
    candidate: Mapping[str, Any], *, brief: Mapping[str, Any]
) -> dict[str, Any]:
    """Expand compact model coverage to the full canonical requirement set."""

    from adaos.services.builder.prototype_context import (
        expand_prototype_requirement_aliases,
    )

    return expand_prototype_requirement_aliases(candidate, brief)


def prepare_binding_repair(candidate: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    from adaos.services.builder.semantic_repair import prepare_binding_repair as prepare
    return prepare(candidate, findings)


def apply_binding_repair(candidate: Mapping[str, Any], repair: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any]:
    from adaos.services.builder.semantic_repair import apply_binding_repair as apply
    return apply(candidate, repair, findings)


def prepare_record_repair(candidate: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    from adaos.services.builder.semantic_repair import prepare_record_repair as prepare
    return prepare(candidate, findings)


def apply_record_repair(candidate: Mapping[str, Any], repair: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any]:
    from adaos.services.builder.semantic_repair import apply_record_repair as apply
    return apply(candidate, repair, findings)


def prepare_collection_repair(candidate: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    from adaos.services.builder.semantic_repair import prepare_collection_repair as prepare
    return prepare(candidate, findings)


def apply_collection_repair(candidate: Mapping[str, Any], repair: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any]:
    from adaos.services.builder.semantic_repair import apply_collection_repair as apply
    return apply(candidate, repair, findings)


def prepare_state_repair(candidate: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Select a bounded repair contract without changing candidate data."""
    from adaos.services.builder.semantic_repair import prepare_state_repair as prepare
    return prepare(candidate, findings)


def apply_state_repair(candidate: Mapping[str, Any], repair: Mapping[str, Any], findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge an in-scope repair; the complete candidate still requires compilation."""
    from adaos.services.builder.semantic_repair import apply_state_repair as apply
    return apply(candidate, repair, findings)


def normalize_semantic_candidate(
    candidate: Mapping[str, Any], *, brief: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate and lower a strict model candidate to the semantic ABI."""

    from adaos.services.builder.semantic_prototype import (
        normalize_semantic_prototype_candidate,
    )

    return normalize_semantic_prototype_candidate(candidate, brief=brief)


def semantic_contract(*, version: str = "v1") -> dict[str, Any]:
    """Return the schema used for semantic Prototype generation."""

    from adaos.services.builder.semantic_prototype import semantic_prototype_contract

    return semantic_prototype_contract(version=version)


def semantic_candidate_contract(*, version: str = "v1") -> dict[str, Any]:
    """Return the strict schema supplied to the Prototype design model."""

    from adaos.services.builder.semantic_prototype import (
        semantic_prototype_candidate_contract,
    )

    return semantic_prototype_candidate_contract(version=version)


def semantic_provider_contract(*, version: str = "v1", locales: tuple[str, ...] = ("en", "ru"), brief: Mapping[str, Any] | None = None, requirement_mode: str = "explicit") -> dict[str, Any]:
    """Return the OpenAI strict-subset projection of the model contract."""

    from adaos.services.builder.semantic_prototype import (
        semantic_prototype_provider_contract,
    )

    return semantic_prototype_provider_contract(version=version, locales=locales, brief=brief, requirement_mode=requirement_mode)


def semantic_generation_guidance() -> dict[str, Any]:
    """Return versioned generic invariants from the executable Core contracts."""
    from adaos.services.builder.semantic_prototype import semantic_prototype_generation_guidance
    return semantic_prototype_generation_guidance()


def mcp_generation_options() -> dict[str, Any]:
    """Return opt-in, least-privilege native Root MCP generation controls."""
    from adaos.services.builder.prototype_mcp import generation_options
    return generation_options()


def mcp_retrieval_index() -> dict[str, Any] | None:
    """Expose the public, digest-pinned guide index only when tools are enabled."""
    from adaos.services.builder.prototype_mcp import enabled, retrieval_index
    return retrieval_index() if enabled() else None


def redact_generation_credentials(value: Any) -> Any:
    """Keep private MCP authentication out of model journals and public receipts."""
    from adaos.services.builder.prototype_mcp import redact_credentials
    return redact_credentials(value)


def compile_generation_messages(messages, *, strategy: str | None = None):
    """Deliver an opt-in exact platform kernel and digest-bound repair context."""
    import os
    selected = strategy or os.getenv("ADAOS_BUILDER_PROTOTYPE_CONTEXT_STRATEGY", "full")
    if selected in {"adaptive", "core-prefetch"}:
        from adaos.services.builder.prototype_context_delivery import compile_prototype_messages
        projected, receipt = compile_prototype_messages(messages, strategy="adaptive")
        if selected == "core-prefetch":
            from adaos.services.builder.prototype_prefetch import prefetch_guidance
            return prefetch_guidance(projected, receipt=receipt)
        return projected, receipt
    from adaos.services.builder.prototype_pipeline import compile_messages
    return compile_messages(messages, strategy=strategy)


def start_data_runtime(definition: Mapping[str, Any]):
    from adaos.services.builder.prototype_runtime import PrototypeDataRuntime

    return PrototypeDataRuntime.start(definition)


def composition_slice(
    webui: Mapping[str, Any],
    target_ref: str,
    *,
    source_revision: str,
    acceptance: list[Mapping[str, Any]] | None = None,
    evidence_budget: int = 5,
    renderer_snapshots: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    from adaos.services.builder.composition import extract_composition_slice

    return extract_composition_slice(
        webui,
        target_ref,
        source_revision=source_revision,
        acceptance=acceptance,
        evidence_budget=evidence_budget,
        renderer_snapshots=renderer_snapshots,
    )


def check_spatial_constraint(
    slice_value: Mapping[str, Any], constraint: Mapping[str, Any]
) -> dict[str, Any]:
    from adaos.services.builder.composition import evaluate_spatial_constraint

    return evaluate_spatial_constraint(slice_value, constraint)


def validate_workflow_slice(
    value: Mapping[str, Any], *, source_definition: Mapping[str, Any]
) -> dict[str, Any]:
    from adaos.services.builder.conversational_prototype import (
        validate_conversational_workflow_slice,
    )

    return validate_conversational_workflow_slice(
        value, source_definition=source_definition
    )


def automation_handoff(**kwargs: Any) -> dict[str, Any]:
    from adaos.services.builder.prototype_handoff import build_automation_handoff

    return build_automation_handoff(**kwargs)


def prepare_reference_repair(candidate: Mapping[str, Any], findings: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    from adaos.services.builder.semantic_repair import prepare_reference_repair as prepare
    return prepare(candidate, findings)


def apply_reference_repair(candidate: Mapping[str, Any], repair: Mapping[str, Any], findings: list[Mapping[str, Any]]) -> dict[str, Any]:
    from adaos.services.builder.semantic_repair import apply_reference_repair as apply
    return apply(candidate, repair, findings)


__all__ = [
    "generation_publication_projection",
    "prepare_generation_journal",
    "generation_journal_dir",
    "history",
    "retain_revision",
    "read_revision",
    "recover_evidenced_revision",
    "prepare_generation_publication",
    "commit_generation_publication",
    "finish_generation_failure",
    "resolve_generation_candidate",
    "configure_generation_profile",
    "generation_profile_metadata",
    "personal_provider_jobs",
    "model_reasoning",
    "model_supports_sampling",
    "prepare_collection_repair",
    "apply_collection_repair",
    "prepare_record_repair",
    "apply_record_repair",
    "prepare_reference_repair",
    "apply_reference_repair",
    "prepare_binding_repair",
    "apply_binding_repair",
    "prepare_state_repair",
    "apply_state_repair",
    "candidate_status",
    "check_spatial_constraint",
    "compile_semantic",
    "compile_semantic_candidate",
    "expand_requirement_aliases",
    "composition_slice",
    "automation_handoff",
    "model_context",
    "provider_jobs",
    "prepare_generation_request",
    "admit_task_source",
    "task_admission_failure",
    "add_reference",
    "reference_context",
    "semantic_revision_context",
    "verify_semantic_source",
    "output_locales",
    "prepare_repair_context",
    "replay_base_ref",
    "prepare_initial_replay",
    "retained_generation_meaning",
    "reconcile_semantic_revision",
    "merge_briefs",
    "normalize_semantic_candidate",
    "semantic_candidate_contract",
    "semantic_contract",
    "semantic_generation_guidance",
    "mcp_generation_options",
    "mcp_retrieval_index",
    "redact_generation_credentials",
    "compile_generation_messages",
    "semantic_provider_contract",
    "start_data_runtime",
    "submit_request",
    "validate_workflow_slice",
]
