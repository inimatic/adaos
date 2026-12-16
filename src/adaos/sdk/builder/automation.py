"""Stable SDK operations for the Builder Automation loop."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any


# The worker-facing discovery contract is limited to observation of the exact task.
__sdk_exports__ = ("get_state", "get_diagnostics")


def _service():
    from adaos.services.builder.automation import BuilderAutomationService

    execution_mode = (
        str(os.getenv("ADAOS_DEV_TOOL_EXECUTION_MODE") or "").strip().lower()
    )
    return BuilderAutomationService.from_context(background=execution_mode != "oneshot")


def standard_prompt_version() -> str:
    """Return the exact standard realization prompt contract in this core build."""

    from adaos.services.builder.automation import STANDARD_PROMPT_VERSION

    return str(STANDARD_PROMPT_VERSION)


def control_reply(result: Mapping[str, Any], *, object_type: str, object_id: str, locale: str = "ru") -> dict[str, Any]:
    """Read-only, bounded chat projection with authenticated evidence drill-down.

    Full service/SDK envelopes remain compatible for internal owners. Apply
    this projection before returning an ordinary control result over the wire.
    No model, submit, recovery or ledger operation is performed here.
    """
    from adaos.services.builder.control_reply import control_reply as project

    return project(result, object_type=object_type, object_id=object_id, locale=locale)


def _foreground_result(
    service: Any,
    result: Mapping[str, Any],
    *,
    object_type: str | None,
    object_id: str | None,
    webspace_id: str,
) -> dict[str, Any]:
    """Replace a queued acknowledgement with the durable final one-shot projection."""

    merged = dict(result or {})
    if bool(getattr(service, "background", True)):
        return merged
    final = service.projection(
        object_type=object_type,
        object_id=object_id,
        webspace_id=webspace_id,
    )
    if not isinstance(final, Mapping):
        return merged
    session = (
        final.get("session") if isinstance(final.get("session"), Mapping) else None
    )
    projection = (
        final.get("automation")
        if isinstance(final.get("automation"), Mapping)
        else None
    )
    if session is not None:
        merged["session"] = dict(session)
    if projection is not None:
        merged["automation"] = dict(projection)
        if projection.get("waiting_for_input"):
            merged.update(ok=True, status="automation_awaiting_input")
            return merged
    final_status = str((session or {}).get("status") or "").strip()
    if final_status:
        merged["status"] = f"automation_{final_status}"
    if final_status in {"completed", "failed", "cancelled", "expired"}:
        merged["ok"] = final_status == "completed"
    return merged


def start(
    *,
    object_type: str,
    object_id: str,
    implementation_brief: str,
    confirmed_technical_application_id: str | None = None,
    webspace_id: str = "desktop",
    conversation_id: str | None = None,
    brief_path: str | None = None,
    change_set_id: str | None = None,
    prototype_handoff: Mapping[str, Any] | None = None,
    development_session_id: str | None = None,
    links: Mapping[str, Any] | None = None,
    execution_budget: Mapping[str, Any] | None = None,
    agent_profile: Mapping[str, Any] | None = None,
    mcp: Mapping[str, Any] | None = None,
    ui_change_authorization: Mapping[str, Any] | None = None,
    companion_manifest_changes: Mapping[str, Any] | None = None,
    expected_prototype_acceptance_digest: str | None = None,
) -> dict[str, Any]:
    """Start or resume implementation from an approved brief."""

    if agent_profile is None:
        from adaos.sdk.developer import prompt_context

        agent_profile = prompt_context.get(object_type, object_id).get(
            "builder_codex_profile"
        )
    if agent_profile and agent_profile.get("model"):
        from adaos.sdk.builder.model_settings import require_local_profile

        require_local_profile(agent_profile)
    service = _service()
    result = (
        service.start_from_execute(
            object_type=object_type,
            object_id=object_id,
            implementation_brief=implementation_brief,
            confirmed_technical_application_id=confirmed_technical_application_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            brief_path=brief_path,
            change_set_id=change_set_id,
            prototype_handoff=prototype_handoff,
            development_session_id=development_session_id,
            links=links,
            execution_budget=execution_budget,
            agent_profile=agent_profile,
            mcp=mcp,
            ui_change_authorization=ui_change_authorization,
            companion_manifest_changes=companion_manifest_changes,
            **({"expected_prototype_acceptance_digest": expected_prototype_acceptance_digest}
               if expected_prototype_acceptance_digest is not None else {}),
        )
        or {}
    )
    return _foreground_result(
        service,
        result,
        object_type=object_type,
        object_id=object_id,
        webspace_id=webspace_id,
    )


def submit(
    text: str,
    *,
    object_type: str | None = None,
    object_id: str | None = None,
    webspace_id: str = "desktop",
    conversation_id: str | None = None,
    development_session_id: str | None = None,
    expected_session_id: str | None = None,
    expected_iteration: int | None = None,
    execution_budget: Mapping[str, Any] | None = None,
    agent_profile: Mapping[str, Any] | None = None,
    ui_change_authorization: Mapping[str, Any] | None = None,
    companion_manifest_changes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Submit a follow-up using the explicitly selected project input scope.

    A host's governed Development Session selection can be newer than its
    retained Automation run. Forward that selection rather than silently
    continuing the old brief. An explicit argument always takes precedence.
    """

    if development_session_id is None and object_type and object_id:
        from adaos.sdk.builder import development_sessions
        from adaos.sdk.core.errors import SdkRuntimeNotInitialized

        try:
            selected = development_sessions.binding_for_selection(
                webspace_id, f"{object_type}:{object_id}"
            )
        except SdkRuntimeNotInitialized:
            selected = None
        if selected:
            development_session_id = str(selected["session"]["session_id"])

    if agent_profile and agent_profile.get("model"):
        from adaos.sdk.builder.model_settings import require_local_profile

        require_local_profile(agent_profile)
    service = _service()
    result = dict(
        service.submit_turn(
            text=text,
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            development_session_id=development_session_id,
            expected_session_id=expected_session_id,
            expected_iteration=expected_iteration,
            execution_budget=execution_budget,
            agent_profile=agent_profile,
            **({'ui_change_authorization': ui_change_authorization} if ui_change_authorization is not None else {}),
            **({'companion_manifest_changes': companion_manifest_changes} if companion_manifest_changes is not None else {}),
        )
        or {}
    )
    if not isinstance(result.get("automation"), Mapping):
        state = service.projection(
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
        )
        if isinstance(state, Mapping):
            result["automation"] = dict(state.get("automation") or {})
    return _foreground_result(
        service,
        result,
        object_type=object_type,
        object_id=object_id,
        webspace_id=webspace_id,
    )


def get_clarification(*, object_type: str, object_id: str) -> dict[str, Any]:
    """Read the current model question batch, exact bindings and retained answers."""
    return _service().clarification_state(object_type=object_type, object_id=object_id)


def answer_clarification(
    *,
    object_type: str,
    object_id: str,
    interaction_id: str,
    expected_generation: int,
    answers: Mapping[str, str],
    idempotency_key: str,
) -> dict[str, Any]:
    """Save partial owner answers; this never starts a model execution."""
    return _service().answer_clarification(
        object_type=object_type,
        object_id=object_id,
        interaction_id=interaction_id,
        expected_generation=expected_generation,
        answers=dict(answers),
        idempotency_key=idempotency_key,
    )


def resume_clarification(
    *,
    object_type: str,
    object_id: str,
    interaction_id: str,
    expected_generation: int,
    confirmed: bool,
) -> dict[str, Any]:
    """Explicitly continue the same Change after every required question is answered."""
    service = _service()
    result = service.resume_clarification(
        object_type=object_type,
        object_id=object_id,
        interaction_id=interaction_id,
        expected_generation=expected_generation,
        confirmed=confirmed,
    )
    return _foreground_result(
        service,
        result,
        object_type=object_type,
        object_id=object_id,
        webspace_id=str((result.get("session") or {}).get("webspace_id") or "desktop"),
    )


def retry_failed(
    *,
    object_type: str,
    object_id: str,
    webspace_id: str = "desktop",
    conversation_id: str | None = None,
    execution_budget: Mapping[str, Any] | None = None,
    agent_profile: Mapping[str, Any] | None = None,
    expected_retained_recovery: Mapping[str, Any] | None = None,
    expected_validation_retry: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Retry an exact failed run, or revalidate its attested retained candidate."""

    service = _service()
    result = (
        service.retry_failed(
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            execution_budget=execution_budget,
            agent_profile=agent_profile,
            **({"expected_retained_recovery": expected_retained_recovery} if expected_retained_recovery is not None else {}),
            **({"expected_validation_retry": expected_validation_retry} if expected_validation_retry is not None else {}),
        )
        or {}
    )
    return _foreground_result(
        service,
        result,
        object_type=object_type,
        object_id=object_id,
        webspace_id=webspace_id,
    )


def return_to_prototype(
    *,
    object_type: str,
    object_id: str,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Ask the built-in Automation LLM to derive a safe, disconnected prototype."""

    instruction = (
        "Workflow transition: derive a new safe Prototype revision from the current Automation result. "
        "Preserve the user-facing information architecture, layout, copy, and interaction intent, but remove "
        "all real service, credential, device, external-network, and production-data bindings. Replace them with "
        "typed contracts plus local mock or internal declarative data suitable for rapid prototyping. Do not "
        "publish or activate a release. Validate the resulting scenario and webui declarations and add or update "
        "tests that prove the prototype has no functional production bindings."
    )
    service = _service()
    result = (
        service.submit_turn(
            text=instruction,
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
            workflow_transition="return_to_prototype",
        )
        or {}
    )
    return _foreground_result(
        service,
        result,
        object_type=object_type,
        object_id=object_id,
        webspace_id=webspace_id,
    )


def get_state(
    *,
    object_type: str | None = None,
    object_id: str | None = None,
    webspace_id: str = "desktop",
    conversation_id: str | None = None,
    include_validation_retry: bool = False,
) -> dict[str, Any]:
    """Return compact status; explicit review may request exact retained validation."""

    service = _service()
    result = dict(
        service.projection(
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
        )
        or {}
    )
    if result.get("error") == "automation_session_not_found" and isinstance(
        result.get("automation"), Mapping
    ):
        result["ok"] = True
        result["session_present"] = False
        result.pop("error", None)
    elif result.get("ok"):
        result.setdefault("session_present", True)
    if include_validation_retry:
        result["validation_retry"] = None
        shown = result.get("session")
        # Routine reads may return the owner's compact status, which
        # intentionally omits the retained validation inputs and budget.
        # Hydrate only the exact failed session explicitly being reviewed.
        if (isinstance(shown, Mapping) and shown.get("status") == "failed"
                and all(shown.get(key) for key in (
                    "object_type", "object_id", "session_id", "current_task_id"
                ))):
            retained = service.get_session(shown["object_type"], shown["object_id"])
            address = ("object_type", "object_id", "session_id", "current_task_id",
                       "iteration", "status")
            shown_failure = shown.get("last_failure") or shown.get("failure") or {}
            current_failure = (retained or {}).get("last_failure") or {}
            if (isinstance(retained, Mapping) and all(
                    retained.get(key) == shown.get(key) for key in address)
                    and shown_failure.get("failure_id") == current_failure.get("failure_id")):
                result["validation_retry"] = service.validation_retry_offer(retained)
    return result


def project_activity_recovery(observation: Mapping[str, Any]) -> dict[str, Any]:
    """Project localized help from the current status without obtaining a retry offer."""
    from adaos.services.builder.activity_experience import project_automation_recovery_copy

    return project_automation_recovery_copy(observation)


def get_diagnostics(
    *,
    object_type: str,
    object_id: str,
    stream: str = "events",
    query: str = "",
    cursor: str | None = None,
    page_size: int = 50,
) -> dict[str, Any]:
    """Read one bounded page of the current Automation task diagnostics."""

    return dict(
        _service().diagnostics(
            object_type=object_type,
            object_id=object_id,
            stream=stream,
            query=query,
            cursor=cursor,
            page_size=page_size,
        )
        or {}
    )


def trial_verification_evidence(
    *,
    object_type: str,
    object_id: str,
    webspace_id: str = "desktop",
) -> dict[str, Any]:
    """Project trusted Automation evidence for Application Trial admission.

    Application evidence is sealed by Automation. Provider-owned effect
    disclosure may additionally be reconstructed from the immutable Automation
    Git commit and an exact content-addressed shared delivery. Browser and live
    runtime observations belong to the later publication gate.
    """

    service = _service()
    state = dict(
        service.projection(
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
        )
        or {}
    )
    automation = (
        state.get("automation") if isinstance(state.get("automation"), Mapping) else {}
    )
    task_id = str(automation.get("task_id") or "").strip()
    session = state.get("session") or {}
    if task_id and "validation_scope" not in session and callable(getattr(service, "get_session", None)):
        session = service.get_session(object_type, object_id) or {}
    # A terminal projection from an older Core may contain only the primary
    # receipt. Never treat that as full Trial qualification.
    if (session.get("current_task_id") == task_id and session.get("validation_scope") in {"owned_artifacts", "changed_paths"}
            and (session.get("completion_readiness") or {}).get("task_id") == task_id
            and not service.checkpoint_coverage(session)["ok"]):
        return {"ok": False, "status": "blocked", "reason": "checkpoint_coverage_incomplete"}
    current_task_ready = bool(
        automation.get("status") == "completed"
        and automation.get("terminal")
        and task_id
        and Path(task_id).name == task_id
    )
    if not current_task_ready:
        # A pre-Trial browser observation can correctly fail because no
        # immutable Trial has been selected yet and then start a repair turn.
        # Do not let that later turn hide the exact sealed Automation result
        # already admitted by the canonical workflow checkpoint.
        try:
            workflow = service._workflow().describe(object_type, object_id)
        except Exception:
            workflow = {}
        workflow_automation = (
            workflow.get("automation")
            if isinstance(workflow.get("automation"), Mapping)
            else {}
        )
        delivery = (
            workflow.get("delivery")
            if isinstance(workflow.get("delivery"), Mapping)
            else {}
        )
        checkpoint_task_id = str(
            workflow_automation.get("head_task_id") or ""
        ).strip()
        checkpoint_ready = bool(
            workflow_automation.get("status") == "completed"
            and delivery.get("status") == "checkpoint"
            and str(delivery.get("checkpoint_change_id") or "").strip()
            and str(delivery.get("package_digest") or "").strip()
            and str(delivery.get("source_revision") or "").strip()
            and checkpoint_task_id
            and Path(checkpoint_task_id).name == checkpoint_task_id
        )
        if checkpoint_ready:
            task_id = checkpoint_task_id
        else:
            return {
                "ok": False,
                "status": "blocked",
                "reason": "completed_automation_required",
            }

    if not task_id:
        return {
            "ok": False,
            "status": "blocked",
            "reason": "completed_automation_required",
        }

    return _sealed_trial_verification_evidence_for_task(
        service,
        task_id=task_id,
        object_id=object_id,
    )


def _sealed_trial_verification_evidence_for_task(
    service: Any,
    *,
    task_id: str,
    object_id: str,
) -> dict[str, Any]:
    """Read one exact terminal worker envelope without projecting session state.

    This is the shared evidence boundary used while Automation finalization is
    still in ``commit_ready``.  Callers must bind ``task_id`` to their current
    session first; this helper independently confines the path and validates
    the sealed result/test/provenance artifacts before returning any evidence.
    """

    task_id = str(task_id or "").strip()
    if not task_id or Path(task_id).name != task_id:
        return {
            "ok": False,
            "status": "blocked",
            "reason": "completed_automation_required",
        }
    run_root = (Path(service.runs_root) / task_id).resolve()
    runs_root = Path(service.runs_root).resolve()
    if not run_root.is_relative_to(runs_root):
        raise ValueError("Automation task path escapes the configured run root")
    result_path = run_root / "output" / "result.json"
    test_report_path = run_root / "output" / "test_report.json"
    if not result_path.is_file() or not test_report_path.is_file():
        return {
            "ok": False,
            "status": "blocked",
            "reason": "automation_evidence_missing",
            "task_id": task_id,
        }

    result = json.loads(result_path.read_text(encoding="utf-8"))
    report = json.loads(test_report_path.read_text(encoding="utf-8"))
    if (
        result.get("status") != "completed"
        or not isinstance(result.get("tests"), Mapping)
        or result["tests"].get("status") != "passed"
        or report.get("status") != "passed"
        or report.get("errors")
    ):
        return {
            "ok": False,
            "status": "blocked",
            "reason": "automation_tests_not_passed",
            "task_id": task_id,
        }

    manifest = (
        result.get("evidence") if isinstance(result.get("evidence"), Mapping) else {}
    )
    artifacts = [
        dict(item)
        for item in manifest.get("artifacts") or ()
        if isinstance(item, Mapping)
    ]
    test_artifact = next(
        (item for item in artifacts if item.get("kind") == "test_report"),
        None,
    )
    provenance_artifact = next(
        (item for item in artifacts if item.get("kind") == "provenance"),
        None,
    )
    if not test_artifact or not provenance_artifact:
        return {
            "ok": False,
            "status": "blocked",
            "reason": "sealed_automation_artifacts_missing",
            "task_id": task_id,
        }

    passed_checks = [
        dict(item)
        for item in report.get("checks") or ()
        if isinstance(item, Mapping) and item.get("ok") is True
    ]
    access_checks = [
        item
        for item in passed_checks
        if str(item.get("path") or "").endswith("test_application_contract.py")
    ]
    if not access_checks:
        return {
            "ok": False,
            "status": "blocked",
            "reason": "access_matrix_test_missing",
            "task_id": task_id,
        }
    behavior_checks = [
        item
        for item in passed_checks
        if str(item.get("path") or "").endswith("test_behavior_contract.py")
    ]
    if not behavior_checks:
        behavior_checks = [
            item
            for item in passed_checks
            if item.get("kind") == "checkpoint_test_contract"
            and not str(item.get("path") or "").endswith(
                "test_application_contract.py"
            )
        ]
    if not behavior_checks:
        return {
            "ok": False,
            "status": "blocked",
            "reason": "behavior_contract_test_missing",
            "task_id": task_id,
        }
    disclosure_checks = [
        item
        for item in passed_checks
        if item.get("kind")
        in {
            "dependency.public_tool_effects.strict",
            "skill.public_tool_effects.strict",
            "shared_delivery.public_tool_effects.strict",
        }
    ]
    # Fail closed until the immutable Project proves that this Application has
    # no provider-owned effect surface.  Root MCP writes are governed by their
    # own access/plan/apply contracts and are not, by themselves, external
    # provider effects.
    disclosure_required = True
    if not disclosure_checks:
        source_commit = str(result.get("commit_hash") or "").strip().lower()
        workspace = run_root / "workspace"
        target_id = str(object_id or "").strip()
        if (
            re.fullmatch(r"[0-9a-f]{40}", source_commit)
            and Path(target_id).name == target_id
            and (workspace / ".git").exists()
        ):

            def committed_text(relative: str) -> str:
                completed = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(workspace),
                        "show",
                        f"{source_commit}:{relative}",
                    ],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                )
                return completed.stdout

            try:
                import yaml

                from adaos.services.builder.shared_delivery import (
                    owned_skill_effect_checks,
                    shared_delivery_effect_checks,
                )

                project = (
                    yaml.safe_load(committed_text(f"projects/{target_id}/project.yaml"))
                    or {}
                )
                webui = json.loads(committed_text(f"scenarios/{target_id}/webui.json"))
                if isinstance(project, Mapping) and isinstance(webui, Mapping):
                    disclosure_required = _project_requires_external_effect_disclosure(
                        project
                    )
                    reconstructed, reconstruction_errors = (
                        shared_delivery_effect_checks(
                            Path(service.state_dir),
                            project=project,
                            webui=webui,
                        )
                    )
                    if not reconstruction_errors:
                        disclosure_checks = reconstructed
                    if not disclosure_checks:
                        components = project.get("components")
                        owned = (
                            components.get("owned")
                            if isinstance(components, Mapping)
                            else []
                        )
                        manifests: dict[str, Mapping[str, Any]] = {}
                        for item in owned or ():
                            if not isinstance(item, Mapping):
                                continue
                            component_ref = str(item.get("ref") or "").strip()
                            if not component_ref.startswith("skill:"):
                                continue
                            skill_id = component_ref.split(":", 1)[1].strip()
                            manifest = yaml.safe_load(
                                committed_text(f"skills/{skill_id}/skill.yaml")
                            ) or {}
                            if isinstance(manifest, Mapping):
                                manifests[skill_id] = manifest
                        reconstructed, reconstruction_errors = (
                            owned_skill_effect_checks(
                                project=project,
                                manifests=manifests,
                            )
                        )
                        if not reconstruction_errors:
                            disclosure_checks = reconstructed
            except (
                OSError,
                ValueError,
                subprocess.SubprocessError,
                json.JSONDecodeError,
                yaml.YAMLError,
            ):
                disclosure_checks = []
    if not disclosure_checks and not disclosure_required:
        disclosure_checks = [
            {
                "kind": "project.external_effects.not_applicable",
                "path": f"projects/{object_id}/project.yaml",
                "ok": True,
            }
        ]
    if not disclosure_checks:
        return {
            "ok": False,
            "status": "blocked",
            "reason": "external_effect_disclosure_check_missing",
            "task_id": task_id,
        }

    def artifact_ref(item: Mapping[str, Any], prefix: str) -> str:
        return (
            f"{prefix}:{item.get('logical_path')}"
            f"#{str(item.get('digest') or '').removeprefix('sha256:')}"
        )

    source_commit = str(result.get("commit_hash") or "").strip()
    if not source_commit:
        return {
            "ok": False,
            "status": "blocked",
            "reason": "automation_source_commit_missing",
            "task_id": task_id,
        }
    behavior_path = str(behavior_checks[0].get("path") or "").strip()
    disclosure_check = disclosure_checks[0]
    disclosure_path = str(disclosure_check.get("path") or "").strip()
    disclosure_prefix = (
        "suite:external-effects:not-applicable:"
        if disclosure_check.get("kind") == "project.external_effects.not_applicable"
        else "suite:external-effects:"
    )
    return {
        "ok": True,
        "status": "ready",
        "task_id": task_id,
        "source_commit": source_commit,
        "release_scope": "trial",
        "regression_evidence": [artifact_ref(test_artifact, "suite:checkpoint")],
        "access_matrix_evidence": list(
            dict.fromkeys(
                "suite:access-matrix:" + str(item.get("path") or "")
                for item in access_checks
            )
        ),
        "pending_action_evidence": ["suite:pending-action:" + behavior_path],
        "audit_evidence": [artifact_ref(provenance_artifact, "provenance")],
        "disclosure_evidence": [disclosure_prefix + disclosure_path],
        "redaction_evidence": ["suite:redaction:" + behavior_path],
        "evidence_manifest_schema": manifest.get("schema"),
    }


def _project_requires_external_effect_disclosure(
    project: Mapping[str, Any],
) -> bool:
    """Return whether an immutable Project owns or consumes provider effects."""

    components = project.get("components")
    if isinstance(components, Mapping):
        for collection in ("owned", "dependencies"):
            for item in components.get(collection) or ():
                if not isinstance(item, Mapping):
                    continue
                if str(item.get("ref") or "").strip().startswith("skill:"):
                    return True

    profile = project.get("permission_profile")
    if not isinstance(profile, Mapping):
        return False
    return any(
        bool(profile.get(field))
        for field in (
            "external_providers",
            "llm_model_use",
            "notifications",
            "background_actions",
        )
    )


def retained_recovery_offer(*, object_type: str, object_id: str) -> dict[str, Any] | None:
    return _service().retained_recovery_offer(object_type, object_id)


def reconcile_checkpoint(*, object_type: str, object_id: str,
                         expected_retained_recovery: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Explicitly recover a failed post-Codex Forge checkpoint without rerunning Codex."""

    return dict(
        _service().reconcile_checkpoint(
            object_type=object_type,
            object_id=object_id,
            expected_retained_recovery=expected_retained_recovery,
        )
        or {}
    )


def repackage_checkpoint(
    *,
    object_type: str,
    object_id: str,
    publication_project_ref: str,
    actor: str,
    idempotency_key: str,
    reason: str = "",
) -> dict[str, Any]:
    """Advance only the owning Project version for validated unchanged source."""

    return dict(
        _service().repackage_checkpoint(
            object_type=object_type,
            object_id=object_id,
            publication_project_ref=publication_project_ref,
            actor=actor,
            idempotency_key=idempotency_key,
            reason=reason,
        )
        or {}
    )


def recover_validated_result(
    *,
    object_type: str,
    object_id: str,
    permission_decision: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Activate a preserved validated result without assigning Codex again."""

    arguments: dict[str, Any] = {
        "object_type": object_type,
        "object_id": object_id,
    }
    # Keep the facade compatible with services and test doubles that predate
    # the explicit Trial permission decision.  Absence and ``None`` have the
    # same meaning here, while forwarding ``None`` needlessly widens the
    # service call contract.
    if permission_decision is not None:
        arguments["permission_decision"] = permission_decision
    return dict(
        _service().recover_validated_result(**arguments)
        or {}
    )


def preflight_preserved_candidate(
    *,
    object_type: str,
    object_id: str,
    source_task_id: str | None = None,
) -> dict[str, Any]:
    """Inspect a retained blocking-feedback candidate without creating a task."""

    return dict(
        _service().preflight_preserved_candidate(
            object_type=object_type,
            object_id=object_id,
            source_task_id=source_task_id,
        )
        or {}
    )


def validate_preserved_candidate(
    *,
    object_type: str,
    object_id: str,
    source_task_id: str | None = None,
    repair_brief: Mapping[str, Any] | None = None,
    validation_timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Queue an admitted preserved candidate with model execution forbidden."""

    arguments = dict(object_type=object_type, object_id=object_id,
                     source_task_id=source_task_id)
    if repair_brief is not None:
        arguments["repair_brief"] = dict(repair_brief)
    if validation_timeout_seconds is not None:
        arguments["validation_timeout_seconds"] = validation_timeout_seconds
    return dict(_service().validate_preserved_candidate(**arguments) or {})


def release_candidate_runtime(
    *,
    object_type: str,
    object_id: str,
    development_session_id: str,
) -> dict[str, Any]:
    """Release a terminal Builder candidate runtime and retain its evidence."""

    return dict(
        _service().release_candidate_runtime(
            object_type=object_type,
            object_id=object_id,
            development_session_id=development_session_id,
        )
        or {}
    )


__all__ = [
    "plan_increment",
    "get_clarification",
    "get_diagnostics",
    "answer_clarification",
    "resume_clarification",
    "get_state",
    "preflight_preserved_candidate",
    "release_candidate_runtime",
    "reconcile_checkpoint",
    "repackage_checkpoint",
    "recover_validated_result",
    "return_to_prototype",
    "retry_failed",
    "start",
    "standard_prompt_version",
    "submit",
    "trial_verification_evidence",
    "validate_preserved_candidate",
]


def plan_increment(**kwargs: Any) -> dict[str, Any]:
    """Inspect B/C/N reuse without executing, accepting or resuming a task."""
    from adaos.services.builder.retained_work import plan_increment as plan
    return plan(**kwargs)
