"""Deterministic Builder lifecycle activities shared by Web, chat, and tools."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
from pathlib import Path
from typing import Any

from adaos.sdk import navigation
from adaos.sdk.builder import automation, workflow
from adaos.sdk.developer import compositions, projects


ACTIVITY_COMMANDS = frozenset(
    {
        "start_automation",
        "retry_automation",
        "request_prototype_derivation",
        "start_trial",
        "accept_trial",
        "reject_trial",
        "begin_publication",
    }
)


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _implementation_brief(state: Mapping[str, Any]) -> str:
    change = _mapping(state.get("change") or state.get("change_set"))
    request = str(change.get("request") or "").strip()
    criteria = [
        str(criterion).strip()
        for issue in change.get("issues") or []
        if isinstance(issue, Mapping)
        for criterion in issue.get("acceptance_criteria") or []
        if str(criterion).strip()
    ]
    if not request:
        raise ValueError("Automation requires an active Change with an implementation brief")
    if not criteria:
        return request
    return request + "\n\nAcceptance criteria:\n- " + "\n- ".join(criteria[:50])


def _candidate_identity(state: Mapping[str, Any]) -> tuple[str, str]:
    delivery = _mapping(state.get("delivery"))
    candidate_id = str(delivery.get("candidate_id") or "").strip()
    digest = str(
        delivery.get("package_digest") or delivery.get("release_digest") or ""
    ).strip()
    if not candidate_id or not digest:
        raise ValueError("Builder lifecycle requires an exact candidate identity")
    return candidate_id, digest


def _published_candidate_matches(
    publication: Mapping[str, Any],
    *,
    candidate_id: str,
    candidate_digest: str,
) -> bool:
    if str(publication.get("status") or "").strip() != "published":
        return False
    release_record = _mapping(publication.get("release_record"))
    published_id = str(
        release_record.get("candidate_id") or publication.get("candidate_id") or ""
    ).strip()
    published_digest = str(
        release_record.get("package_digest")
        or release_record.get("release_digest")
        or publication.get("package_digest")
        or publication.get("release_digest")
        or ""
    ).strip()
    return published_id == candidate_id and published_digest == candidate_digest


def _admit_native_cbs_trial(
    *, object_id: str, project_id: str, candidate_id: str, release_digest: str,
    task_id: str, workflow_basis: Mapping[str, Any],
) -> dict[str, Any] | None:
    from adaos.sdk.core._ctx import require_ctx
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService

    state_dir = Path(require_ctx("sdk.builder.lifecycle").paths.state_dir()).resolve()
    return NativeApplicationCBSAdmissionService(state_dir).admit_builder_trial(
        workflow=workflow_basis, object_id=object_id, project_id=project_id,
        candidate_id=candidate_id, release_digest=release_digest, task_id=task_id,
        source="sdk.builder.lifecycle.prepare_trial",
    )


def _candidate_preparation_failure_is_known(exc: Exception) -> bool:
    """Return whether Root conclusively rejected the request without an unknown outcome."""

    # A bounded local catalog lock timeout happens before this process can
    # mutate Candidate authority. It is retryable, but its outcome is not
    # ambiguous: keep the Change at the exact checkpoint instead of forcing an
    # operator-only reconciliation intended for lost remote responses.
    from adaos.services.artifact_pipeline.publication import TrialPermissionReviewRequired
    from adaos.services.artifact_pipeline.source_validation import (
        SourceValidationError,
        SourceValidationTimeout,
        SourceValidationUnavailable,
    )
    from adaos.services.mutation_lock import MutationLockTimeout

    if isinstance(exc, (MutationLockTimeout, SourceValidationError, SourceValidationTimeout,
                        SourceValidationUnavailable, TrialPermissionReviewRequired)):
        return True
    # Root attaches the Dev Ticket when checks fail before Candidate creation.
    if isinstance(exc.__cause__, SourceValidationError):
        return True

    try:
        status_code = int(getattr(exc, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return False
    if 400 <= status_code < 500 and status_code != 408:
        return True
    exception_type = type(exc)
    return (
        exception_type.__module__.startswith("adaos.services.artifact_pipeline")
        and exception_type.__name__.endswith("Error")
    )


def _trial_workflow_attempt_key(
    idempotency_key: str, delivery: Mapping[str, Any]
) -> str:
    """Give a completed known failure a fresh canonical workflow attempt."""

    finished_at = str(delivery.get("activation_finished_at") or "").strip()
    if str(delivery.get("status") or "").strip() != "checkpoint" or not finished_at:
        return idempotency_key
    evidence = (
        finished_at + "\0" + str(delivery.get("activation_error") or "").strip()
    )
    retry = hashlib.sha256(evidence.encode("utf-8")).hexdigest()[:16]
    return f"{idempotency_key}:retry:{retry}"


def _trial_run_id(workflow_attempt_key: str) -> str:
    run_id = f"trial:{workflow_attempt_key}"
    if len(run_id) <= 160:
        return run_id
    digest = hashlib.sha256(workflow_attempt_key.encode("utf-8")).hexdigest()
    return f"trial:{digest}"


def prepare_trial(
    object_type: str,
    object_id: str,
    *,
    actor: str,
    idempotency_key: str,
    source_webspace_id: str = "desktop",
    target_webspace_id: str | None = None,
    publication_project_ref: str | None = None,
    permission_decision: bool | Mapping[str, Any] | None = None,
    verification_evidence: Mapping[str, Any] | None = None,
    application_id: str | None = None,
    _workflow_basis: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    state = dict(_workflow_basis) if _workflow_basis is not None else workflow.get_state(object_type, object_id)
    delivery = _mapping(state.get("delivery"))
    automation_state = _mapping(state.get("automation"))
    change = _mapping(state.get("change") or state.get("change_set"))
    originating_change_id = str(change.get("change_id") or change.get("change_set_id") or "").strip()

    def _transition(*args, metadata=None, **kwargs):
        details = dict(metadata or {})
        if originating_change_id:
            details["originating_change_id"] = originating_change_id
        return workflow.transition(*args, metadata=details, **kwargs)

    if str(automation_state.get("status") or "") != "completed":
        raise ValueError("Trial requires completed Automation")
    delivery_status = str(delivery.get("status") or "")
    if _workflow_basis is not None and originating_change_id:
        observed = workflow.get_delivery_checkpoint(object_type, object_id, change_id=originating_change_id)
        observed_delivery = _mapping(observed.get('delivery'))
        if (observed_delivery.get('status') in {'activating', 'trial'}
                and observed_delivery.get('source_revision') == delivery.get('source_revision')
                and observed_delivery.get('checkpoint_change_id') == delivery.get('checkpoint_change_id')):
            # Its own selected Candidate is output of this admitted operation,
            # not an external change of the immutable implementation basis.
            delivery_status = 'activating'
        elif (observed_delivery.get('status') == 'checkpoint'
                and all(observed_delivery.get(key) == delivery.get(key) for key in
                        ('source_revision', 'checkpoint_change_id', 'package_digest'))):
            # A known permission rejection closes the workflow attempt, not
            # the admitted Application operation. Its owner-approved replay
            # requires a fresh attempt key at the same immutable checkpoint.
            delivery = observed_delivery
            delivery_status = 'checkpoint'
    if delivery_status not in {"checkpoint", "activating"}:
        raise ValueError("Trial requires an exact Automation checkpoint or resumable activation")
    change_ids = list(
        dict.fromkeys(
            [
                *(
                    str(item).strip()
                    for item in change.get("member_change_ids") or []
                    if str(item).strip()
                ),
                str(delivery.get("checkpoint_change_id") or "").strip(),
            ]
        )
    )
    change_ids = [item for item in change_ids if item]
    source_webspace = str(source_webspace_id or "desktop").strip() or "desktop"
    trial_webspace = str(target_webspace_id or "").strip()
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

    topology = WebspaceRelationshipRegistry.from_context()
    production = topology.resolve_production_host(trial_webspace or source_webspace)
    if trial_webspace and trial_webspace != production:
        raise ValueError("Trial target must be a production Webspace, not Preview")
    trial_webspace = production
    workflow_attempt_key = _trial_workflow_attempt_key(idempotency_key, delivery)
    started: dict[str, Any] | None = None
    if delivery_status == "checkpoint":
        # New preparation needs the original input basis. An activating
        # operation resumes its immutable/idempotent Candidate: its own output
        # may already have changed runtime selection before an interrupted ack.
        # Native placement still enforces current installation/base admission.
        from adaos.services.builder.release_basis import references, require_change_basis
        if references(change):
            from adaos.sdk.core._ctx import require_ctx
            owner = require_ctx("sdk.builder.lifecycle.implementation_basis")
            owner = getattr(owner, "authority_context", None) or owner
            require_change_basis(owner.paths.state_dir(), change)
        started = _transition(
            object_type,
            object_id,
            "candidate_preparation_started",
            actor=actor,
            metadata={
                "confirmed": True,
                "run_id": _trial_run_id(workflow_attempt_key),
                "idempotency_key": f"{workflow_attempt_key}:start",
            },
        )
    validation_evidence = {
        "status": "passed",
        "validator": "builder.release.preflight",
        "checkpoint_package_digest": delivery.get("package_digest"),
        "checkpoint_source_revision": delivery.get("source_revision"),
        "automation_task_id": automation_state.get("head_task_id"),
        "change_id": change.get("change_id") or change.get("change_set_id"),
    }
    scope = navigation.runtime_scope()
    from adaos.services.applications.development import publication_stage
    publication_stage("testing")
    try:
        stale_candidate = str(delivery.get("replaces_candidate_id") or "").strip()
        project_ref = str(publication_project_ref or "").strip()
        if project_ref and not project_ref.startswith("project:"):
            raise ValueError("publication_project_ref must use project:<id>")
        if project_ref:
            # A project-backed Builder checkpoint must always be composed into a
            # fresh immutable project candidate.  ``replaces_candidate_id`` is
            # evidence about the superseded checkpoint, not a reason to route
            # the component through the standalone candidate rebase path.
            result = compositions.prepare_candidate(
                project_ref.split(":", 1)[1],
                source_kind=object_type,
                source_name=object_id,
                source_revision=str(delivery.get("source_revision") or "").strip(),
                change_ids=change_ids,
                validation_evidence=validation_evidence,
                target_webspace_id=trial_webspace,
                target_space_kind="workspace",
                target_zone=str(scope.get("zone") or "").strip() or None,
                target_subnet_id=str(scope.get("subnet_id") or "").strip() or None,
                idempotency_key=idempotency_key,
                permission_decision=permission_decision,
            )
        elif stale_candidate:
            result = projects.prepare_rebased_candidate(
                stale_candidate,
                object_type,
                object_id,
                validation_evidence=validation_evidence,
                target_webspace_id=trial_webspace,
                target_space_kind="workspace",
                target_zone=str(scope.get("zone") or "").strip() or None,
                target_subnet_id=str(scope.get("subnet_id") or "").strip() or None,
                idempotency_key=idempotency_key,
                permission_decision=permission_decision,
            )
        else:
            result = projects.prepare_candidate(
                object_type,
                object_id,
                change_ids=change_ids,
                validation_evidence=validation_evidence,
                target_webspace_id=trial_webspace,
                target_space_kind="workspace",
                target_zone=str(scope.get("zone") or "").strip() or None,
                target_subnet_id=str(scope.get("subnet_id") or "").strip() or None,
                idempotency_key=idempotency_key,
                permission_decision=permission_decision,
            )
    except Exception as exc:
        action = (
            "candidate_preparation_failed"
            if _candidate_preparation_failure_is_known(exc)
            else "candidate_preparation_unknown"
        )
        _transition(
            object_type,
            object_id,
            action,
            actor=actor,
            metadata={
                "error": str(exc),
                "idempotency_key": (
                    f"{workflow_attempt_key}:failure"
                    if action == "candidate_preparation_failed"
                    else f"{workflow_attempt_key}:unknown"
                ),
            },
        )
        raise
    if not bool(result.get("ok", True)) or result.get("error"):
        failed = _transition(
            object_type,
            object_id,
            "candidate_preparation_failed",
            actor=actor,
            metadata={
                "error": result.get("error")
                or result.get("status")
                or "trial_failed",
                "idempotency_key": f"{workflow_attempt_key}:failure",
            },
        )
        return {**dict(result), "ok": False, "workflow": failed.get("workflow")}
    candidate = _mapping(result.get("candidate"))
    release = _mapping(result.get("release"))
    candidate_id = str(candidate.get("candidate_id") or "").strip()
    release_digest = str(
        candidate.get("release_digest") or release.get("release_digest") or ""
    ).strip()
    package_digest = str(candidate.get("package_digest") or "").strip()
    if not candidate_id or not release_digest or not package_digest:
        _transition(
            object_type,
            object_id,
            "candidate_preparation_unknown",
            actor=actor,
            metadata={
                "error": "candidate_identity_incomplete",
                "idempotency_key": f"{workflow_attempt_key}:unknown",
            },
        )
        raise ValueError("Candidate preparation returned incomplete immutable identity")
    publication_stage("verification")
    try:
        from adaos.sdk.builder import applications

        # Core proved the accepted component tree inside the complete Project,
        # then independently restored and tested that exact remote generation.
        # Preserve both identities instead of treating a new Git commit as a
        # different accepted implementation or rewriting the worker envelope.
        source_checkpoint = _mapping(result.get("source_checkpoint"))
        source_basis = _mapping(result.get("automation_source_basis"))
        if source_checkpoint:
            if (source_basis.get("source_revision") != delivery.get("source_revision")
                    or source_basis.get("project_id") != release.get("project_id")):
                raise ValueError("Whole-Project Trial differs from accepted Automation basis")
            verification_evidence = {
                **dict(verification_evidence or {}),
                "automation_source_commit": (verification_evidence or {}).get("source_commit"),
                "source_commit": source_checkpoint["commit"],
                "source_snapshot_digest": source_checkpoint["snapshot_digest"],
            }
        access_verification = applications.verify_candidate_access(
            str(release.get("project_id") or ""),
            candidate_id,
            evidence=verification_evidence,
            actor_ref=actor,
            **({"application_id": application_id} if application_id is not None else {}),
        )
    except Exception as exc:
        _transition(
            object_type,
            object_id,
            "candidate_preparation_failed",
            actor=actor,
            metadata={
                "error": str(exc),
                "candidate_id": candidate_id,
                "release_digest": release_digest,
                "idempotency_key": f"{workflow_attempt_key}:access-verification-failure",
            },
        )
        raise
    result = {**dict(result), "application_verification": access_verification}
    cbs_admission = None
    if object_type == "scenario":
        try:
            cbs_admission = _admit_native_cbs_trial(
                object_id=object_id,
                project_id=str(release.get("project_id") or "").strip(),
                candidate_id=candidate_id,
                release_digest=release_digest,
                task_id=str(automation_state.get("head_task_id") or "").strip(),
                workflow_basis=state,
            )
        except Exception as exc:
            _transition(
                object_type,
                object_id,
                "candidate_preparation_failed",
                actor=actor,
                metadata={
                    "error": str(exc),
                    "candidate_id": candidate_id,
                    "release_digest": release_digest,
                    "idempotency_key": f"{workflow_attempt_key}:cbs-admission-failure",
                },
            )
            raise
        if cbs_admission is not None:
            result["cbs_admission"] = cbs_admission
    activation = _mapping(result.get("trial_activation"))
    target_scenario = str(_mapping(activation.get("target")).get("scenario_id") or "").strip()
    # A change in an owned skill is delivered as the complete Application.
    # Its immutable activation identifies the entry Scenario to admit on the desktop.
    places_application = object_type == "scenario" or bool(project_ref and target_scenario)
    publication_stage("confirming")
    if places_application and activation:
        from adaos.sdk.builder.applications import place_local_trial

        try:
            admitted = place_local_trial(
                candidate_id,
                webspace_id=trial_webspace,
                actor_ref=actor,
                **({"application_id": application_id} if application_id is not None else {}),
            )
            admitted_activation = _mapping(admitted.get("trial_activation"))
            admitted_candidate = _mapping(admitted_activation.get("candidate_ref"))
            admitted_selection = _mapping(admitted.get("runtime_selection"))
            if (
                str(admitted_activation.get("status") or "") != "active"
                or str(admitted_candidate.get("candidate_id") or "") != candidate_id
                or str(admitted_candidate.get("package_digest") or "")
                != package_digest
                or str(admitted_candidate.get("release_digest") or "")
                != release_digest
                or str(admitted_selection.get("release_digest") or "")
                != release_digest
            ):
                raise ValueError(
                    "Trial decision or immutable identity changed during placement; "
                    "reload Builder"
                )
        except Exception as exc:
            _transition(
                object_type,
                object_id,
                "candidate_preparation_failed",
                actor=actor,
                metadata={
                    "error": str(exc),
                    "candidate_id": candidate_id,
                    "release_digest": release_digest,
                    "idempotency_key": f"{workflow_attempt_key}:placement-failure",
                },
            )
            raise
        activation = admitted["trial_activation"]
        result = dict(result) | admitted
    completed = _transition(
        object_type,
        object_id,
        "candidate_prepared",
        actor=actor,
        metadata={
            "confirmed": True,
            "candidate_id": candidate_id,
            "release": f"{release.get('project_id')}@{release.get('version')}",
            "release_digest": release_digest,
            "package_digest": package_digest,
            "base_release": candidate.get("base_release"),
            "base_release_digest": candidate.get("base_release_digest"),
            "trial_workspace": result.get("trial_workspace"),
            "permission_decision": permission_decision,
            "application_verification": {
                "required": bool(access_verification.get("required")),
                "status": access_verification.get("status"),
                "application_id": access_verification.get("application_id"),
                "report_digest": _mapping(
                    access_verification.get("verification")
                ).get("report", {}).get("report_digest"),
            },
            "run_id": f"candidate:{candidate_id}:prepare",
            "idempotency_key": f"{workflow_attempt_key}:success",
        },
    )
    completed_workflow = _mapping(completed.get("workflow"))
    if places_application and activation:
        # Runtime refresh may record a Preview selection while placement is awaited.
        current = workflow.get_state(object_type, object_id)
        current_change = _mapping(current.get('change') or current.get('change_set'))
        if originating_change_id and originating_change_id != str(current_change.get('change_id') or current_change.get('change_set_id') or ''):
            return {**dict(result), 'workflow': completed_workflow, 'started': started,
                    'resumed': delivery_status == 'activating',
                    'workflow_observation': 'newer_authoring_change_preserved'}
        current_delivery = _mapping(current.get("delivery"))
        if any(current_delivery.get(key) != value for key, value in {
            "status": "trial",
            "candidate_id": candidate_id,
            "package_digest": package_digest,
            "release_digest": release_digest,
        }.items()):
            raise ValueError("Trial decision or immutable identity changed during placement; reload Builder")
        completed_workflow = current
    activation_target = _mapping(activation.get("target"))
    if places_application and activation:
        placed = workflow.record_project_placement(
            object_type,
            object_id,
            {
                "kind": "trial",
                "result_ref": {
                    "kind": "candidate",
                    "id": candidate_id,
                    "version": str(release.get("version") or "").strip(),
                    "digest": package_digest,
                },
                "target": {
                    "zone": activation_target.get("zone"),
                    "subnet_id": activation_target.get("subnet_id"),
                    "webspace_id": activation_target.get("webspace_id") or trial_webspace,
                    "space_kind": activation_target.get("space_kind") or "workspace",
                },
                "scenario_id": target_scenario or object_id,
                "data_mode": activation.get("data_mode") or "empty",
                "runtime_binding": activation.get("runtime_binding") or {},
                "trial_activation_ref": activation.get("activation_id"),
                "safety": activation.get("safety_evidence") or {},
            },
            expected_generation=int(completed_workflow.get("generation") or 0),
        )
        completed_workflow = _mapping(placed.get("workflow"))
    return {
        **dict(result),
        "workflow": completed_workflow,
        "started": started,
        "resumed": delivery_status == "activating",
    }


def decide_trial(
    object_type: str,
    object_id: str,
    *,
    accepted: bool,
    actor: str,
    idempotency_key: str,
    expected_candidate_id: str | None = None,
    expected_candidate_digest: str | None = None,
    review_feedback: str | None = None,
) -> dict[str, Any]:
    if review_feedback is not None and (not isinstance(review_feedback, str) or not 1 <= len(review_feedback.strip()) <= 2000):
        raise ValueError("A Trial review note must have between 1 and 2000 characters")
    state = workflow.get_state(object_type, object_id)
    candidate_id, candidate_digest = _candidate_identity(state)
    if (expected_candidate_id is not None or expected_candidate_digest is not None) and (
        candidate_id, candidate_digest
    ) != (expected_candidate_id, expected_candidate_digest):
        raise ValueError("The reviewed Candidate changed; reopen its changelog")
    evidence_refs: list[str] = []
    if accepted and _mapping(state.get("delivery")).get("status") == "trial":
        from adaos.services.applications.journey_observation import SITE_STUDIO, site_studio_beta_evidence

        if object_type in {"project", "scenario"} and object_id == SITE_STUDIO:
            from adaos.sdk.core._ctx import require_ctx

            state_dir = Path(require_ctx("sdk.builder.lifecycle").paths.state_dir())
            release_digest = str(_mapping(state.get("delivery")).get("release_digest") or "")
            evidence_refs.append(site_studio_beta_evidence(state_dir, candidate_id, release_digest))
    try:
        decided = projects.decide_candidate(
            candidate_id,
            accepted=accepted,
            observations=[
                {
                    "actor": actor,
                    "decision": "accepted_for_publication"
                    if accepted
                    else "changes_requested",
                    "idempotency_key": idempotency_key,
                    "evidence_refs": evidence_refs,
                    **({"review_feedback": review_feedback.strip()} if review_feedback is not None else {}),
                }
            ],
        )
    except Exception:
        # The authoritative decision can succeed before local compensation or
        # workflow projection. Resume only when the exact immutable Candidate
        # already records the requested terminal decision.
        observed = projects.get_candidate(candidate_id)
        observed_candidate = _mapping(observed.get("candidate"))
        expected_status = "accepted" if accepted else "rejected"
        if (str(observed_candidate.get("candidate_id") or "") != candidate_id
                or str(observed_candidate.get("status") or "") != expected_status
                or str(observed_candidate.get("package_digest") or "") != candidate_digest):
            raise
        decided = observed
    local_compensation = None
    if not accepted:
        from adaos.sdk.core._ctx import require_ctx
        from adaos.services.applications.local_release_transition import (
            reconcile_rejected_local_trial,
        )

        decided_candidate = _mapping(decided.get("candidate"))
        local_compensation = reconcile_rejected_local_trial(
            require_ctx("sdk.builder.lifecycle"),
            candidate_id,
            str(decided_candidate.get("release_digest") or "").strip(),
        )
    # Candidate decision is authoritative and can commit before its Builder
    # projection.  A later Publication failure moves the Change to
    # reconciliation_required while retaining that accepted decision.  Do not
    # try to replay accept_trial from that state: resume the explicit
    # reconciliation/publication path instead.
    projected = workflow.get_state(object_type, object_id)
    if _candidate_identity(projected) != (candidate_id, candidate_digest):
        raise ValueError("The reviewed Candidate decision was recorded. Refresh the replacement before deciding on it")
    projected_delivery = _mapping(projected.get("delivery"))
    projected_publication = _mapping(projected.get("publication"))
    decision_already_projected = (
        accepted
        and (
            str(projected_delivery.get("status") or "").strip()
            in {"accepted", "published"}
            or (
                str(projected_delivery.get("status") or "").strip() == "unknown"
                and str(projected_publication.get("status") or "").strip()
                in {"unknown", "ready", "publishing", "published"}
            )
        )
    )
    if not accepted and projected_delivery.get("status") == "rejected" and projected_delivery.get("decided_at"):
        decision_already_projected = True
    if decision_already_projected:
        return {
            **dict(decided),
            "workflow": projected,
            "local_compensation": local_compensation,
            "duplicate": True,
        }
    transitioned = workflow.transition(
        object_type,
        object_id,
        "candidate_accepted" if accepted else "candidate_rejected",
        actor=actor,
        expected_generation=projected.get("generation"),
        metadata={
            "confirmed": True,
            "candidate_id": candidate_id,
            "candidate_digest": candidate_digest,
            "observations": _mapping(decided.get("candidate")).get("trials") or [],
            "evidence_refs": evidence_refs,
            "run_id": f"candidate:{candidate_id}:decision",
            "idempotency_key": idempotency_key,
        },
    )
    return {
        **dict(decided),
        "workflow": transitioned.get("workflow"),
        "local_compensation": local_compensation,
    }


def publish_candidate(
    object_type: str,
    object_id: str,
    *,
    actor: str,
    idempotency_key: str,
    expected_candidate_id: str | None = None,
    expected_candidate_digest: str | None = None,
) -> dict[str, Any]:
    state = workflow.get_state(object_type, object_id)
    candidate_id, candidate_digest = _candidate_identity(state)
    if expected_candidate_id is not None and (candidate_id, candidate_digest) != (expected_candidate_id, expected_candidate_digest):
        raise ValueError("The reviewed Candidate changed; reopen its changelog")
    automation_state = _mapping(state.get("automation"))
    delivery_state = _mapping(state.get("delivery"))
    publication_state = _mapping(state.get("publication"))
    publication_status = str(publication_state.get("status") or "not_started").strip()
    if _published_candidate_matches(
        publication_state,
        candidate_id=candidate_id,
        candidate_digest=candidate_digest,
    ):
        return {
            "ok": True,
            "status": "published",
            "duplicate": True,
            "workflow": workflow.get_state(object_type, object_id),
        }
    published_or_publishing_current = (
        publication_status == "publishing"
        and str(publication_state.get("candidate_id") or "").strip() == candidate_id
    )
    publication_attempt_key = idempotency_key
    if (
        publication_status == "unknown"
        and str(delivery_state.get("status") or "").strip() == "unknown"
        and str(delivery_state.get("candidate_id") or "").strip() == candidate_id
    ):
        # Reconciliation is repeatable after each distinct unknown
        # Publication attempt.  Scope its idempotency key to the current
        # workflow generation so an older successful reconciliation cannot be
        # replayed after a later attempt has returned to
        # reconciliation_required.
        reconciliation_generation = int(state.get("generation") or 0)
        reconciled = workflow.transition(
            object_type,
            object_id,
            "reconcile_publication",
            actor=actor,
            metadata={
                "evidence_refs": [f"candidate:{candidate_id}:idempotent-promotion-resume"],
                "run_id": f"candidate:{candidate_id}:reconcile-publication",
                "idempotency_key": (
                    f"{idempotency_key}:reconcile:{reconciliation_generation}"
                ),
            },
        )
        reconciled_workflow = _mapping(reconciled.get("workflow"))
        reconciled_generation = int(
            reconciled_workflow.get("generation") or int(state.get("generation") or 0) + 1
        )
        publication_attempt_key = f"{idempotency_key}:resume:{reconciled_generation}"
    elif (
        publication_status == "ready"
        and publication_state.get("reconciled_at")
        and str(delivery_state.get("status") or "").strip() == "accepted"
        and str(delivery_state.get("candidate_id") or "").strip() == candidate_id
    ):
        publication_attempt_key = (
            f"{idempotency_key}:resume:{int(state.get('generation') or 0)}"
        )
    if not published_or_publishing_current:
        workflow.transition(
            object_type,
            object_id,
            "publication_started",
            actor=actor,
            metadata={
                "confirmed": True,
                "run_id": f"candidate:{candidate_id}:publish",
                "idempotency_key": f"{publication_attempt_key}:start",
            },
        )
    try:
        result = projects.promote_candidate(
            candidate_id,
            permission_decision={
                "approved": True,
                "actor": actor,
                "actor_type": "user",
                "approval_id": f"candidate:{candidate_id}:publication",
            },
        )
    except Exception as exc:
        workflow.transition(
            object_type,
            object_id,
            "publication_unknown",
            actor=actor,
            metadata={
                "error": str(exc),
                "idempotency_key": f"{publication_attempt_key}:unknown",
            },
        )
        raise
    status = str(result.get("status") or "").strip().lower()
    if status == "stale":
        workflow.transition(
            object_type,
            object_id,
            "publication_failed",
            actor=actor,
            metadata={
                "error": "candidate_stale",
                "idempotency_key": f"{publication_attempt_key}:failure",
            },
        )
        stale = workflow.transition(
            object_type,
            object_id,
            "candidate_stale",
            actor=actor,
            metadata={
                "candidate_id": candidate_id,
                "rebase_plan": result.get("rebase_plan"),
                "idempotency_key": f"{publication_attempt_key}:stale",
            },
        )
        return {**dict(result), "workflow": stale.get("workflow")}
    if not bool(result.get("ok", True)) or result.get("error"):
        failed = workflow.transition(
            object_type,
            object_id,
            "publication_failed",
            actor=actor,
            metadata={
                "error": result.get("error") or status or "publication_failed",
                "idempotency_key": f"{publication_attempt_key}:failure",
            },
        )
        return {**dict(result), "ok": False, "workflow": failed.get("workflow")}
    completed = workflow.transition(
        object_type,
        object_id,
        "publish",
        actor=actor,
        metadata={
            "version": result.get("version"),
            "release": result.get("release"),
            "candidate_id": candidate_id,
            "candidate_digest": candidate_digest,
            "task_id": automation_state.get("head_task_id"),
            "apply_evidence": result.get("apply_evidence"),
            "run_id": f"candidate:{candidate_id}:published",
            "idempotency_key": f"{publication_attempt_key}:success",
        },
    )
    return {**dict(result), "workflow": completed.get("workflow")}


def invoke_activity_command(
    command: str,
    object_type: str,
    object_id: str,
    *,
    actor: str,
    idempotency_key: str,
    input_value: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    token = str(command or "").strip()
    if token not in ACTIVITY_COMMANDS:
        raise ValueError(f"unsupported Builder lifecycle activity command: {token}")
    details = {**dict(metadata or {}), **dict(input_value or {})}
    webspace_id = str(details.get("webspace_id") or "desktop").strip() or "desktop"
    conversation_id = str(details.get("conversation_id") or "").strip() or None
    if token == "start_automation":
        state = workflow.get_state(object_type, object_id)
        change = _mapping(state.get("change") or state.get("change_set"))
        return automation.start(
            object_type=object_type,
            object_id=object_id,
            implementation_brief=str(details.get("implementation_brief") or "").strip()
            or _implementation_brief(state),
            confirmed_technical_application_id=str(
                details.get("confirmed_technical_application_id") or ""
            ).strip()
            or None,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
            change_set_id=str(
                change.get("change_id") or change.get("change_set_id") or ""
            ).strip()
            or None,
            execution_budget=details.get("execution_budget"),
        )
    if token == "retry_automation":
        if details.get("expected_retained_recovery") is not None and str(details.get("implementation_brief") or "").strip():
            raise ValueError("A confirmed retained recovery cannot start new model work")
        if not str(details.get("implementation_brief") or "").strip():
            return automation.retry_failed(object_type=object_type, object_id=object_id,
                webspace_id=webspace_id, conversation_id=conversation_id,
                **({"expected_retained_recovery": details["expected_retained_recovery"]}
                   if details.get("expected_retained_recovery") is not None else {}))
        return automation.submit(
            str(details["implementation_brief"]),
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
            conversation_id=conversation_id,
        )
    if token == "request_prototype_derivation":
        return automation.return_to_prototype(
            object_type=object_type,
            object_id=object_id,
            webspace_id=webspace_id,
        )
    if token == "start_trial":
        recovery = details.get("expected_retained_recovery")
        if recovery is not None:
            if (recovery.get("command") != "start_trial" or recovery.get("failed_stage") != "checkpoint_coverage"
                    or recovery.get("model_policy") != "forbid"):
                raise ValueError("The confirmed checkpoint recovery changed")
            return automation.reconcile_checkpoint(object_type=object_type, object_id=object_id,
                                                   expected_retained_recovery=recovery)
        verification_evidence = (
            dict(details["verification_evidence"])
            if isinstance(details.get("verification_evidence"), Mapping)
            else automation.trial_verification_evidence(
                object_type=object_type,
                object_id=object_id,
                webspace_id=webspace_id,
            )
        )
        if verification_evidence.get("ok") is not True:
            if verification_evidence.get("reason") == "checkpoint_coverage_incomplete":
                offer = automation.retained_recovery_offer(object_type=object_type, object_id=object_id)
                if offer and offer.get("failed_stage") == "checkpoint_coverage":
                    return automation.reconcile_checkpoint(object_type=object_type, object_id=object_id,
                                                           expected_retained_recovery=offer)
            raise ValueError(
                "Builder Trial verification evidence is unavailable: "
                + str(
                    verification_evidence.get("reason")
                    or verification_evidence.get("status")
                    or "unknown"
                )
            )
        publication_project_ref = str(
            details.get("publication_project_ref") or ""
        ).strip()
        if not publication_project_ref:
            project = compositions.project_for_component(
                f"{object_type}:{object_id}"
            )
            if isinstance(project, Mapping):
                publication_project_ref = str(project.get("ref") or "").strip()
        # A user-confirmed primary Application Trial belongs to the same
        # durable operation owner as the Applications UI. This path preserves
        # permission review and continuation instead of surfacing a raw SDK
        # exception as an unknown conversational outcome.
        from adaos.services.policy.caller import current_caller
        caller = current_caller()
        if (caller and caller.ref().startswith("user:") and object_type == "scenario"
                and publication_project_ref.startswith("project:")
                and not details.get("target_webspace_id")):
            from adaos.sdk.builder import applications

            app = applications._application_for_project(publication_project_ref.split(":", 1)[1])
            if app is not None and applications._primary_scenario(app) == object_id:
                operation = applications.create_trial(
                    app.application_id, actor_ref=caller.ref(),
                    subnet_ref=applications._local_subnet_ref(), capability="applications.develop",
                    expected_revision=app.revision, idempotency_key=idempotency_key,
                    source_webspace_id=webspace_id,
                    permission_decision=(details.get("permission_decision")
                        if isinstance(details.get("permission_decision"), (bool, Mapping)) else None),
                    verification_evidence=verification_evidence,
                )
                return {**dict(operation.get("result") or {}),
                        "ok": operation["status"] == "succeeded",
                        "development_operation": {key: operation.get(key) for key in
                            ("operation_id", "status", "stage", "recovery_reason")}}
        return prepare_trial(
            object_type,
            object_id,
            actor=actor,
            idempotency_key=idempotency_key,
            source_webspace_id=webspace_id,
            target_webspace_id=str(details.get("target_webspace_id") or "").strip()
            or None,
            publication_project_ref=publication_project_ref or None,
            permission_decision=(
                details.get("permission_decision")
                if isinstance(details.get("permission_decision"), (bool, Mapping))
                else None
            ),
            verification_evidence=verification_evidence,
        )
    if token in {"accept_trial", "reject_trial"}:
        return decide_trial(
            object_type,
            object_id,
            accepted=token == "accept_trial",
            actor=actor,
            idempotency_key=idempotency_key,
            expected_candidate_id=details.get("expected_candidate_id"),
            expected_candidate_digest=details.get("expected_candidate_digest"),
            review_feedback=details.get("review_feedback"),
        )
    return publish_candidate(
        object_type,
        object_id,
        actor=actor,
        idempotency_key=idempotency_key,
        expected_candidate_id=(
            str(details.get("expected_candidate_id") or "").strip() or None
        ),
        expected_candidate_digest=(
            str(details.get("expected_candidate_digest") or "").strip() or None
        ),
    )


__all__ = [
    "ACTIVITY_COMMANDS",
    "decide_trial",
    "invoke_activity_command",
    "prepare_trial",
    "publish_candidate",
]
