"""Core contracts for submitting and observing Builder Prototype requests."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from hashlib import sha256
from typing import Any, Literal, Protocol
from uuid import uuid4

from adaos.services.builder_intent import capture_intent, compile_prototype_brief
from .errors import PrototypeBriefUnavailable, SemanticBaselineDrift


class PrototypeExecutionPort(Protocol):
    """Execution boundary below the public Builder SDK."""

    adapter_id: str

    def submit_turn(
        self, payload: Mapping[str, Any], *, timeout_seconds: float
    ) -> Mapping[str, Any]: ...

    def get_session(
        self,
        session_id: str,
        *,
        webspace_id: str,
        timeout_seconds: float,
    ) -> Mapping[str, Any]: ...


def _edit_outcome(
    execution: Mapping[str, Any], *, scenario_id: str, previous_revision: str
) -> dict[str, str]:
    """Translate the addressed execution owner's evidence for a signed chat decision."""
    if execution.get("ok") is not True:
        resolution = execution.get("message")
        reason = execution.get("status")
        if reason == "prototype_current_source_unavailable":
            return {"status": "rejected", "reason_code": reason}
        if (reason in {"semantic_implementation_resolution_required", "prototype_visible_target_required"}
                and isinstance(resolution, str) and resolution.strip()):
            return {"status": "input_required", "reason_code": reason, "message": resolution}
        questions = execution.get("questions")
        if (execution.get("error") == "prototype_task_interpretation_rejected"
                and execution.get("next_action") == "answer_material_questions"
                and isinstance(questions, list) and 1 <= len(questions) <= 3
                and all(isinstance(question, str) and question.strip() for question in questions)):
            return {"status": "input_required", "reason_code": "prototype_clarification_required",
                    "message": "\n".join(f"{index}. {question.strip()}" for index, question in enumerate(questions, 1))}
        return {"status": "input_required", "reason_code": "prototype_owner_unavailable"}
    if execution.get("scenario_id") != scenario_id:
        return {"status": "input_required", "reason_code": "prototype_target_mismatch"}

    if (execution.get("status") == "source_already_migrated" and execution.get("migration_ref")
            and (execution.get("ui_revision") or {}).get("revision") == previous_revision):
        return {"status": "succeeded", "receipt_ref": "semantic-source-current:" + previous_revision}
    if execution.get("status") in {"locale_delta_ready", "locale_current", "interface_locales_saved"} and execution.get("receipt_ref"):
        return {"status": "succeeded", "receipt_ref": execution["receipt_ref"]}
    if execution.get("status") == "llm_pending":
        job = execution.get("llm_job")
        if isinstance(job, Mapping) and job.get("status") in ("queued", "running"):
            job_id = job.get("job_id")
            if isinstance(job_id, str) and job_id.strip():
                return {"status": "dispatched", "attempt_id": job_id}
    snapshot = execution.get("ui_revision")
    patch = execution.get("patch")
    if isinstance(snapshot, Mapping) and isinstance(patch, Mapping) and patch.get("status") == "applied":
        revision = snapshot.get("revision")
        if (isinstance(revision, str) and revision.strip() and revision != previous_revision
                and patch.get("revision") == revision and execution.get("status") != "llm_pending"):
            return {"status": "succeeded", "receipt_ref": revision}

    return {"status": "input_required", "reason_code": "prototype_result_unconfirmed"}


def submit_request(
    port: PrototypeExecutionPort,
    statement: str,
    *,
    webspace_id: str,
    locale: str,
    conversation_context: Mapping[str, Any] | None = None,
    interface_context: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    source_kind: Literal["chat", "api", "e2e", "unknown"] = "api",
    expected_ui_revision: str | None = None,
    auto_apply: bool = True,
    timeout_seconds: float = 300.0,
    reviewed_context: Callable[[dict[str, Any], str, str | None], None] | None = None,
) -> dict[str, Any]:
    """Admit one user turn before delegating execution through a named port."""

    text = str(statement or "").strip()
    if not text:
        raise ValueError("Builder Prototype request statement is required")
    target_webspace = str(webspace_id or "").strip()
    if not target_webspace:
        raise ValueError("Builder Prototype request webspace_id is required")
    language = str(locale or "").strip().lower() or "en"
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    meta.pop("reviewed_native_edit", None)
    meta.pop("builder_reviewed_working_source_ref", None)
    meta.pop("builder_interface_locales", None)
    meta.setdefault("message_id", f"m.builder.request.{uuid4().hex}")
    source_ref = meta.get("source_message_id") if source_kind == "chat" else None
    from .task_spec import selected_target_ref
    project_ref = selected_target_ref(meta)
    intent = capture_intent(
        text,
        locale=language,
        project_ref=project_ref,
        change_ref=meta.get("builder_change_ref"),
        source={
            "kind": source_kind,
            "ref": str(source_ref or meta["message_id"]),
        },
    )
    brief = compile_prototype_brief(
        intent,
        interface_context=interface_context,
    )
    from .task_spec import compile_task_spec
    task_spec = compile_task_spec(intent, brief)
    payload = {
        "text": text,
        "webspace_id": target_webspace,
        "auto_apply": bool(auto_apply),
        "conversation_context": dict(conversation_context or {}),
        "_meta": {
            **meta,
            "webspace_id": target_webspace,
            "source_webspace_id": target_webspace,
            "locale": language,
            "prototype_intent_id": intent["intent_id"],
            "prototype_brief_digest": brief["digest"],
            "prototype_intent": intent,
            "prototype_brief": brief,
            "prototype_task_spec": task_spec,
            "prototype_request_source": source_kind,
        },
    }
    if expected_ui_revision is not None:
        if not isinstance(expected_ui_revision, str) or not 1 <= len(expected_ui_revision.strip()) <= 180:
            raise ValueError("A retained prototype revision is required")
        payload["expected_ui_revision"] = expected_ui_revision.strip()
    from .semantic_request_scope import matches_reviewed_edit, request_target
    target_ref = None
    selected = meta.get('builder_selected_target') or {}
    from .semantic_edit_requests import parse_request
    semantic_request = (selected.get('object_type') == 'scenario'
                        and (source_kind == 'chat' or parse_request(text) is not None))
    if meta.get('builder_semantic_edit_mode') in {'bounded_ops', 'full_document', 'option_set'} or semantic_request:
        if selected.get('object_type') != 'scenario' or not selected.get('object_id'):
            raise ValueError('A bounded SDK edit requires an explicit scenario target')
        target_ref = 'scenario:' + str(selected['object_id'])
        thread_id = 'prompt-project:' + target_ref
        for key in ('thread_id', 'conversation_thread_id', 'conversation_topic_id', 'topic_id'):
            if meta.get(key) and meta[key] != thread_id:
                raise ValueError('The selected semantic project and conversation target disagree')
        payload['_meta']['thread_id'] = thread_id
        payload['_meta']['builder_topic'] = {'scenario_id': selected['object_id'], 'thread_id': thread_id}
    reviewed_submission = None
    if source_kind == "chat":
        submission = {
            "project_ref": project_ref,
            "change_ref": meta.get("builder_change_ref"),
            "prototype_revision": payload.get("expected_ui_revision"),
            "webspace_id": target_webspace,
            "source_message_id": source_ref,
            "conversation_id": meta.get("conversation_id"),
            "thread_id": meta.get("thread_id"),
            "response_id": meta["message_id"],
            "input_text": text,
        }
        if matches_reviewed_edit(submission):
            payload["_meta"]["reviewed_native_edit"] = True
            if target_ref:
                reviewed_submission = submission
    try:
        execution = None
        if reviewed_submission is not None:
            if (auto_apply and not meta.get("builder_reference_receipts")
                    and meta.get("builder_semantic_context_mode") != "replace"):
                from .semantic_continuation import continue_reviewed_label
                from .surface import builder_turn_decision, normalize_builder_locale
                from .webui_continuation import continue_reviewed_webui

                locale_key = normalize_builder_locale(language)
                execution = _continue_localization(reviewed_submission, locale=language)
                if execution is None:
                    execution = continue_reviewed_webui(reviewed_submission, locale=locale_key)
                if execution is None:
                    try:
                        execution = continue_reviewed_label(reviewed_submission)
                    except PrototypeBriefUnavailable:
                        execution = continue_reviewed_webui(reviewed_submission, locale=locale_key, original_brief_missing=True)
                        if execution is None:
                            raise
                if execution is not None and execution.get("status") == "prototype_visible_target_required":
                    execution["message"] = builder_turn_decision(execution["status"], language)
            if execution is None and reviewed_context is not None:
                reviewed_context(payload["_meta"], selected["object_id"], payload.get("expected_ui_revision"))
        if execution is None:
            with request_target(target_ref):
                execution = port.submit_turn(payload, timeout_seconds=max(0.1, timeout_seconds))
    except PrototypeBriefUnavailable as missing:
        if reviewed_submission is None:
            raise
        from .surface import builder_turn_decision

        reason = "prototype_current_source_unavailable"
        execution = {
            "ok": False, "status": reason,
            "source_diagnostic": {"code": "prototype_brief_unavailable",
                                  "brief_ref": missing.brief_ref, "brief_digest": missing.brief_digest},
        }
    except SemanticBaselineDrift as conflict:
        if reviewed_submission is None:
            raise
        from .surface import builder_turn_decision
        reason = "semantic_implementation_resolution_required"
        message = builder_turn_decision(reason, language)
        if conflict.commands:
            locale = language.split("-", 1)[0]
            labels = ", ".join((row.get(locale) or next(iter(row.values())))[:100] for row in conflict.commands[:3])
            message = builder_turn_decision("semantic_implementation_command_resolution", language).format(commands=labels)
        execution = {"ok": False, "status": reason, "message": message}
    if not isinstance(execution, Mapping):
        raise RuntimeError("Builder Prototype execution port returned a non-object")
    if execution.get("status") == "prototype_current_source_unavailable":
        from .surface import builder_turn_decision

        execution = {**execution, "message": builder_turn_decision(execution["status"], language)}
    receipt = {
        "schema": "adaos.builder.prototype_request_receipt.v1",
        "intent": intent,
        "brief": brief,
        "task_spec": task_spec,
        "execution_adapter": str(port.adapter_id),
    }
    if source_kind == "chat" and target_ref and expected_ui_revision is not None:
        receipt["decision_outcome"] = _edit_outcome(
            execution, scenario_id=selected["object_id"], previous_revision=payload["expected_ui_revision"]
        )
    return {
        **dict(execution),
        "sdk": receipt,
    }


def _apply_design_basis(meta: dict[str, Any], scenario_id: str, expected_revision: str | None) -> None:
    """Carry retained design and effective reasoning into confirmed Prototype turns."""
    from adaos.sdk.core.authoring import _authoring_context
    from adaos.sdk.developer import prompt_context
    from .generation_profiles import profile_metadata
    from .interface_locales import current_interface_locales
    from .workflow import BuilderWorkflowService

    with _authoring_context("builder.prototype.design_basis", effect="observe"):
        preferences = prompt_context.get("scenario", scenario_id)
        meta["builder_interface_locales"] = (preferences.get("builder_interface_locales")
                                           or list(current_interface_locales(meta.get("locale"))))
        basis = preferences.get("prototype_basis")
        effort = preferences.get("builder_llm_selected_reasoning_effort")
        profile = preferences.get("llm_profile") or {}
        effort_key = "builder_llm_reasoning_effort"
        if (effort and meta.get("builder_llm_model") == preferences.get("builder_llm_model")
                and meta.get("builder_ai_resource_ref") == profile.get("resource_ref")
                and meta.get("builder_ai_expected_binding") == profile.get("binding_ref")
                and effort_key not in profile_metadata(preferences.get("prototype_generation_profile"))):
            meta.setdefault(effort_key, effort)
        workflow = BuilderWorkflowService.from_context()
        state = workflow.lifecycle_state("scenario", scenario_id)
        head = state["prototype"]
        working_source_digest = None
        change = state.get("change") or {}
        if (not basis and expected_revision and head.get("head_revision") == expected_revision
                and not head.get("publication_ref") and state.get("active_phase") == "prototype"
                and "change:" + str(change.get("change_id") or "") == meta.get("builder_change_ref")):
            evidence = {ref for run in change.get("runs", ()) if run.get("activity") == "prototype_revision_recorded"
                        and f"ui_revision:{expected_revision}" in run.get("output_refs", ())
                        for ref in run.get("evidence_refs", ()) if ref.startswith("sha256:")}
            if evidence:
                from adaos.services.resources.prototype import prototype_webui_digest
                from .prototype_history import PrototypeHistoryService

                source = workflow.project_root("scenario", scenario_id) / "webui.json"
                if (not source.is_file() or source.stat().st_size > 32 * 1024 * 1024
                        or "sha256:" + sha256(source.read_bytes()).hexdigest() not in evidence):
                    raise ValueError("The reviewed working presentation changed before Prototype generation")
                retained = PrototypeHistoryService(workflow).read("scenario", scenario_id, expected_revision)
                working_source_digest = prototype_webui_digest(retained["after_webui"])
    references = meta.get("builder_reference_receipts") or []
    if basis:
        meta.update(builder_reference_receipts=[basis["reference"], *references], builder_llm_output_mode="semantic_v2")
        if head.get("publication_ref") and head["head_revision"] == expected_revision:
            meta["builder_revision_design_mode"] = "redesign"
    elif working_source_digest:
        from adaos.sdk.builder import prototype

        with _authoring_context("builder.prototype.working_source_reference", effect="mutate"):
            history = prototype.design_history_reference(
                scenario_id, explicit_references=references, expected_revision=expected_revision,
                expected_webui_digest=working_source_digest,
            )
        if history is None:
            raise ValueError("The existing application context exceeds the Prototype reference allowance")
        meta.update(builder_reference_receipts=[*references, history], builder_llm_output_mode="semantic_v2",
                    builder_task_pipeline="1", builder_reviewed_working_source_ref=history["ref"])


def _continue_localization(submission, *, locale):
    from .interface_locales import locale_request

    if not (request := locale_request(submission["input_text"])):
        return None
    from adaos.sdk.builder import localization
    from adaos.sdk.core.authoring import _authoring_context, _require_authoring_access
    from .workflow import BuilderWorkflowService, _LOCK

    identity = submission["project_ref"].partition(":")[2]
    operation, value = request
    with _authoring_context("builder.prototype.localization", effect="mutate"), _LOCK:
        _require_authoring_access(effect="mutate")
        workflow = BuilderWorkflowService.from_context()
        gate = workflow.prototype_edit_context("scenario", identity)
        if (submission["change_ref"] != "change:" + str((gate.get("change") or {}).get("change_id"))
                or not gate["capabilities"]["can_edit_prototype"]
                or submission["prototype_revision"] != workflow.current_prototype_revision("scenario", identity)):
            return {"ok": False, "status": "prototype_current_source_unavailable"}
        if operation == "configure":
            result = localization.configure(identity, languages=list(value), user_locale=locale)
            return {"ok": True, "status": "interface_locales_saved", "scenario_id": identity,
                    "locale_settings": result, "receipt_ref": "interface-locales:" + ",".join(value)}
        delta = localization.plan(identity, locale=value)
        current = not delta["missing"] and not delta["attach_resource"]
        return {"ok": True, "status": "locale_current" if current else "locale_delta_ready", "scenario_id": identity,
                "localization_delta": delta,
                "receipt_ref": ("locale-current:" if current else "localization-delta:") + delta["delta_digest"]}


def candidate_status(
    port: PrototypeExecutionPort,
    session_id: str,
    *,
    webspace_id: str,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Read one candidate session without exposing backend tool addressing."""

    token = str(session_id or "").strip()
    if not token:
        raise ValueError("Builder candidate session_id is required")
    target_webspace = str(webspace_id or "").strip()
    if not target_webspace:
        raise ValueError("Builder candidate webspace_id is required")
    execution = port.get_session(
        token,
        webspace_id=target_webspace,
        timeout_seconds=max(0.1, timeout_seconds),
    )
    if not isinstance(execution, Mapping):
        raise RuntimeError("Builder Prototype execution port returned a non-object")
    return {
        **dict(execution),
        "sdk": {
            "schema": "adaos.builder.prototype_candidate_status.v1",
            "session_id": token,
            "execution_adapter": str(port.adapter_id),
        },
    }


__all__ = [
    "PrototypeExecutionPort",
    "candidate_status",
    "submit_request",
]
