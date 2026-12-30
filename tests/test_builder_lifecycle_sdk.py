from __future__ import annotations

from adaos.sdk.builder import lifecycle
from adaos.services.artifact_pipeline.publication import TrialPermissionReviewRequired
from adaos.services.artifact_pipeline.source_validation import SourceValidationTimeout, SourceValidationUnavailable
from adaos.services.mutation_lock import MutationLockTimeout
import pytest


def test_retry_preserves_original_request_without_starting_a_replacement(monkeypatch):
    observed = []
    monkeypatch.setattr(lifecycle.automation, "retry_failed", lambda **kw: observed.append(kw) or {"status": "resumed"})
    monkeypatch.setattr(lifecycle.automation, "submit", lambda *args, **kw: pytest.fail("A retry submitted new instructions"))
    result = lifecycle.invoke_activity_command("retry_automation", "scenario", "recipes", actor="user:test",
        idempotency_key="resume.original", metadata={"webspace_id": "desktop", "conversation_id": "chat.1"})
    assert result["status"] == "resumed"
    assert observed == [{"object_type": "scenario", "object_id": "recipes", "webspace_id": "desktop",
                         "conversation_id": "chat.1"}]


@pytest.mark.parametrize("signed", [False, True])
def test_trial_start_queues_known_missing_checkpoint_recovery(monkeypatch, signed):
    from adaos.sdk.builder.workflow import _decision_receipt

    recovery = {"task_id": "task.validated", "command": "start_trial", "operation": "builder.trial.prepare",
                "failed_stage": "checkpoint_coverage", "model_policy": "forbid", "missing_refs": ["skill:recipes_skill"]}
    seen = []
    result = {"ok": True, "status": "automation_recovery_queued", "model_started": False,
              "session": {"status": "commit_ready", "current_task_id": "task.validated", "finalizing_task_id": "task.validated"}}
    monkeypatch.setattr(lifecycle.automation, "trial_verification_evidence",
                        lambda **_kw: {"ok": False, "reason": "checkpoint_coverage_incomplete"})
    monkeypatch.setattr(lifecycle.automation, "retained_recovery_offer", lambda **_kw: recovery)
    monkeypatch.setattr(lifecycle.automation, "reconcile_checkpoint", lambda **kw: seen.append(kw) or result)
    monkeypatch.setattr(lifecycle, "prepare_trial", lambda *_a, **_kw: pytest.fail("Cannot start Trial with missing checkpoints"))
    outcome = lifecycle.invoke_activity_command("start_trial", "scenario", "recipes", actor="user:test",
        idempotency_key="trial.recovery", metadata={"expected_retained_recovery": recovery} if signed else {})
    assert outcome == result and seen[0]["expected_retained_recovery"] == recovery
    receipt = _decision_receipt({**result, "invocation": {"command": {"command_id": "start_trial"},
        "invocation_id": "invocation:1", "response_ref": {"id": "response:1"}}, "workflow": {}})
    assert receipt == {"status": "dispatched", "attempt_id": "task.validated"}


@pytest.mark.parametrize("operation", [{}, {"development_operation": {"status": "failed"}}])
def test_trial_storage_block_has_a_definitive_decision_receipt(operation):
    from adaos.sdk.builder.workflow import _decision_receipt

    receipt = _decision_receipt({
        **operation, "ok": False, "status": "blocked", "error": "source_storage_reserve_required",
        "invocation": {"command": {"command_id": "start_trial"},
                       "invocation_id": "invocation:1", "response_ref": {"id": "response:1"}},
    })

    assert receipt == {"status": "rejected", "reason_code": "source_storage_reserve_required"}


@pytest.fixture(autouse=True)
def production_host(monkeypatch):
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry
    from adaos.sdk.builder import applications

    monkeypatch.setattr(WebspaceRelationshipRegistry, "resolve_production_host", lambda self, value: value)
    monkeypatch.setattr(
        applications,
        "verify_candidate_access",
        lambda project_id, candidate_id, **_kwargs: {
            "required": False,
            "status": "not_required",
            "project_id": project_id,
            "candidate_id": candidate_id,
        },
    )
    def place(candidate_id, *, webspace_id, actor_ref):
        return {"ok": True, "trial_activation": {
            "activation_id": f"trial:{candidate_id}", "data_mode": "empty",
            "target": {"webspace_id": webspace_id, "space_kind": "workspace"},
        }}
    monkeypatch.setattr(applications, "place_local_trial", place)


def _checkpoint_state() -> dict:
    return {
        "automation": {"status": "completed", "head_task_id": "task-1"},
        "prototype": {
            "acceptance": {"digest": "sha256:" + "9" * 64},
        },
        "delivery": {
            "status": "checkpoint",
            "checkpoint_change_id": "change-1",
            "package_digest": "sha256:" + "a" * 64,
            "source_revision": "b" * 40,
        },
        "change": {
            "change_id": "change-1",
            "member_change_ids": ["change-1"],
        },
    }


def test_fresh_preparation_rejects_changed_basis_before_provider_or_workflow(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from adaos.sdk.core import _ctx
    from adaos.services.builder import release_basis
    state = _checkpoint_state()
    state['change']['runs'] = [{'activity':'plan_change_set', 'input_refs':['implementation_basis:'+'a'*64]}]
    monkeypatch.setattr(lifecycle.workflow, 'get_state', lambda *_: state)
    monkeypatch.setattr(_ctx, 'require_ctx', lambda *_: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda:tmp_path)))
    monkeypatch.setattr(release_basis, 'require_change_basis', lambda *_: (_ for _ in ()).throw(ValueError('basis changed')))
    monkeypatch.setattr(lifecycle.workflow, 'transition', lambda *_a, **_kw: pytest.fail('No mutation before basis admission'))
    monkeypatch.setattr(lifecycle.projects, 'prepare_candidate', lambda *_a, **_kw: pytest.fail('No new Candidate before basis admission'))
    with pytest.raises(ValueError, match='basis changed'):
        lifecycle.prepare_trial('scenario','example',actor='agent:test',idempotency_key='same')


def test_activating_resume_does_not_treat_its_own_selected_output_as_a_new_basis(monkeypatch):
    from adaos.services.builder import release_basis
    state = _checkpoint_state()
    state['delivery']['status'] = 'activating'
    state['change']['runs'] = [{'activity':'plan_change_set', 'input_refs':['implementation_basis:'+'a'*64]}]
    monkeypatch.setattr(lifecycle.workflow, 'get_state', lambda *_: state)
    monkeypatch.setattr(release_basis, 'require_change_basis', lambda *_: pytest.fail('Resume must keep its admitted input and Candidate'))
    transitions=[]
    monkeypatch.setattr(lifecycle.workflow, 'transition', lambda _k,_p,action,**_kw: transitions.append(action) or {})
    def resume(*_args, **kwargs):
        assert kwargs['idempotency_key'] == 'same'
        raise RuntimeError('retained transport interruption')
    monkeypatch.setattr(lifecycle.projects, 'prepare_candidate', resume)
    with pytest.raises(RuntimeError, match='retained transport'):
        lifecycle.prepare_trial('scenario','example',actor='agent:test',idempotency_key='same')
    assert transitions == ['candidate_preparation_unknown']


def test_approved_replay_uses_fresh_attempt_on_the_same_checkpoint(monkeypatch):
    from copy import deepcopy

    basis = _checkpoint_state()
    observed = deepcopy(basis)
    observed["delivery"].update(activation_error="permission required",
                                activation_finished_at="2026-12-09T16:13:12+00:00")
    monkeypatch.setattr(lifecycle.workflow, "get_delivery_checkpoint", lambda *_, **__: observed)
    transitions = []
    monkeypatch.setattr(lifecycle.workflow, "transition", lambda _kind, _name, action, **kwargs:
                        transitions.append((action, kwargs["metadata"])) or {})
    decision = {"approved": True, "reviewed_release_digest": "sha256:" + "c" * 64}

    def prepare(*_, **kwargs):
        assert kwargs["idempotency_key"] == "original-trial"
        assert kwargs["permission_decision"] == decision
        raise TrialPermissionReviewRequired(["workspace.read"])

    monkeypatch.setattr(lifecycle.projects, "prepare_candidate", prepare)
    with pytest.raises(TrialPermissionReviewRequired):
        lifecycle.prepare_trial("scenario", "recipes", actor="user:owner", idempotency_key="original-trial",
                                _workflow_basis=basis, permission_decision=decision)
    assert transitions[0][0] == "candidate_preparation_started"
    assert transitions[0][1]["idempotency_key"].startswith("original-trial:retry:")
    assert transitions[-1][0] == "candidate_preparation_failed"
    assert basis["delivery"].get("activation_finished_at") is None


def test_prepare_trial_rejects_preview_target_before_starting_workflow(monkeypatch):
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *args: _checkpoint_state())
    monkeypatch.setattr(lifecycle.workflow, "transition", lambda *args, **kwargs: pytest.fail("Invalid target must not start work"))
    monkeypatch.setattr(WebspaceRelationshipRegistry, "resolve_production_host", lambda *args: "desktop")
    with pytest.raises(ValueError, match="production"):
        lifecycle.prepare_trial("scenario", "example", actor="user:test", idempotency_key="trial",
                                target_webspace_id="desktop-dev")


def test_prepare_trial_uses_one_waiting_then_result_transition(monkeypatch) -> None:
    from adaos.sdk.builder import applications

    transitions: list[tuple[str, dict]] = []
    verification_calls: list[dict] = []
    cbs_calls: list[dict] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: _checkpoint_state())
    monkeypatch.setattr(
        applications,
        "verify_candidate_access",
        lambda project_id, candidate_id, **kwargs: verification_calls.append(
            {"project_id": project_id, "candidate_id": candidate_id, **kwargs}
        )
        or {
            "required": True,
            "status": "passed",
            "application_id": "app_recipes",
            "verification": {"report": {"report_digest": "sha256:" + "f" * 64}},
        },
    )

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_candidate",
        lambda *_args, **_kwargs: {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate-1",
                "release_digest": "sha256:" + "c" * 64,
                "package_digest": "sha256:" + "d" * 64,
                "base_release": "recipes@0.1.0",
                "base_release_digest": "sha256:" + "e" * 64,
            },
            "release": {
                "project_id": "recipes",
                "version": "0.2.0",
                "release_digest": "sha256:" + "c" * 64,
            },
            "trial_workspace": "trial://candidate-1",
        },
    )
    monkeypatch.setattr(
        lifecycle,
        "_admit_native_cbs_trial",
        lambda **kwargs: cbs_calls.append(dict(kwargs))
        or {
            "status": "admitted",
            "requirements_total": 1,
            "requirements_resolved": 1,
        },
    )

    result = lifecycle.prepare_trial(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="trial-1",
        verification_evidence={"source_commit": "b" * 40},
    )

    assert [item[0] for item in transitions] == [
        "candidate_preparation_started",
        "candidate_prepared",
    ]
    assert transitions[0][1]["idempotency_key"] == "trial-1:start"
    assert transitions[1][1]["idempotency_key"] == "trial-1:success"
    assert transitions[1][1]["candidate_id"] == "candidate-1"
    assert result["workflow"]["governed"]["state"] == "candidate_prepared"
    assert result["application_verification"]["status"] == "passed"
    assert result["cbs_admission"]["status"] == "admitted"
    assert cbs_calls == [
        {
            "object_id": "recipes",
            "project_id": "recipes",
            "candidate_id": "candidate-1",
            "release_digest": "sha256:" + "c" * 64,
            "task_id": "task-1",
            "workflow_basis": _checkpoint_state(),
        }
    ]
    assert verification_calls == [
        {
            "project_id": "recipes",
            "candidate_id": "candidate-1",
            "evidence": {"source_commit": "b" * 40},
            "actor_ref": "user:test",
        }
    ]
    assert result["resumed"] is False


def test_retained_trial_basis_uses_originating_change_without_reading_new_authoring(monkeypatch):
    basis = _checkpoint_state()
    monkeypatch.setattr(lifecycle.workflow, 'get_state', lambda *a: pytest.fail('read newer authoring'))
    monkeypatch.setattr(lifecycle.workflow, 'get_delivery_checkpoint', lambda *a, **k: {})
    monkeypatch.setattr(lifecycle.navigation, 'runtime_scope', lambda: {})
    transitions = []
    monkeypatch.setattr(lifecycle.workflow, 'transition', lambda *a, **k:
        transitions.append(k['metadata']) or {'workflow': {'generation': 9}})
    monkeypatch.setattr(lifecycle.projects, 'prepare_candidate', lambda *a, **k: {
        'ok': True, 'candidate': {'candidate_id': 'retained', 'package_digest': 'sha256:package',
                                'release_digest': 'sha256:release'},
        'release': {'project_id': 'mail', 'release_digest': 'sha256:release'}})
    result = lifecycle.prepare_trial('skill', 'mail', actor='user:owner', idempotency_key='retained',
                                    _workflow_basis=basis)
    assert result['candidate']['candidate_id'] == 'retained'
    assert all(m['originating_change_id'] == 'change-1' for m in transitions)


def test_prepare_trial_resumes_observed_candidate_without_restarting(monkeypatch) -> None:
    state = _checkpoint_state()
    state["delivery"]["status"] = "activating"
    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_candidate",
        lambda *_args, **_kwargs: {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate-1",
                "release_digest": "sha256:" + "c" * 64,
                "package_digest": "sha256:" + "d" * 64,
            },
            "release": {"project_id": "recipes", "version": "0.2.0"},
        },
    )

    result = lifecycle.prepare_trial(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="trial-1",
    )

    assert [item[0] for item in transitions] == ["candidate_prepared"]
    assert transitions[0][1]["idempotency_key"] == "trial-1:success"
    assert result["resumed"] is True


def test_prepare_trial_keeps_checkpoint_retryable_after_conclusive_root_rejection(
    monkeypatch,
) -> None:
    from adaos.services.root.client import RootHttpError

    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: _checkpoint_state())

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_candidate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RootHttpError(
                "invalid project composition lock",
                status_code=400,
                error_code="errors.invalid_project_composition_lock",
            )
        ),
    )

    with pytest.raises(RootHttpError):
        lifecycle.prepare_trial(
            "scenario",
            "recipes",
            actor="user:test",
            idempotency_key="trial-invalid-lock",
        )

    assert [item[0] for item in transitions] == [
        "candidate_preparation_started",
        "candidate_preparation_failed",
    ]
    assert transitions[1][1]["idempotency_key"] == "trial-invalid-lock:failure"


def test_prepare_trial_uses_fresh_workflow_attempt_after_known_failure(
    monkeypatch,
) -> None:
    request_key = "trial-retry-" + "x" * 140
    state = _checkpoint_state()
    state["delivery"].update(
        {
            "activation_finished_at": "2026-11-04T12:29:19+00:00",
            "activation_error": "runtime was fenced",
        }
    )
    transitions: list[tuple[str, dict]] = []
    candidate_calls: list[dict] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_candidate",
        lambda *_args, **kwargs: candidate_calls.append(dict(kwargs))
        or {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate-retry",
                "release_digest": "sha256:" + "c" * 64,
                "package_digest": "sha256:" + "d" * 64,
            },
            "release": {"project_id": "recipes", "version": "0.2.0"},
        },
    )

    lifecycle.prepare_trial(
        "skill",
        "recipes",
        actor="user:test",
        idempotency_key=request_key,
    )

    start_key = transitions[0][1]["idempotency_key"]
    assert start_key.startswith(request_key + ":retry:")
    assert start_key.endswith(":start")
    assert transitions[0][1]["run_id"].startswith("trial:")
    assert len(transitions[0][1]["run_id"]) <= 160
    assert transitions[1][1]["idempotency_key"] == start_key.removesuffix(
        ":start"
    ) + ":success"
    assert candidate_calls[0]["idempotency_key"] == request_key


@pytest.mark.parametrize("error", [
    MutationLockTimeout("catalog is busy"),
    SourceValidationTimeout("test time budget exhausted"),
    SourceValidationUnavailable("test environment changed"),
    TrialPermissionReviewRequired(["workspace.read"]),
])
def test_prepare_trial_keeps_checkpoint_retryable_after_known_preparation_failure(
    monkeypatch,
    error,
) -> None:
    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: _checkpoint_state())

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_candidate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(error),
    )

    with pytest.raises(type(error)):
        lifecycle.prepare_trial(
            "scenario",
            "recipes",
            actor="user:test",
            idempotency_key="trial-catalog-busy",
        )

    assert [item[0] for item in transitions] == [
        "candidate_preparation_started",
        "candidate_preparation_failed",
    ]
    assert transitions[1][1]["idempotency_key"] == "trial-catalog-busy:failure"


def test_prepare_trial_requires_reconciliation_after_unknown_transport_outcome(
    monkeypatch,
) -> None:
    from adaos.services.root.client import RootHttpError

    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: _checkpoint_state())

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_candidate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RootHttpError("response lost", status_code=0)
        ),
    )

    with pytest.raises(RootHttpError):
        lifecycle.prepare_trial(
            "scenario",
            "recipes",
            actor="user:test",
            idempotency_key="trial-response-lost",
        )

    assert [item[0] for item in transitions] == [
        "candidate_preparation_started",
        "candidate_preparation_unknown",
    ]
    assert transitions[1][1]["idempotency_key"] == "trial-response-lost:unknown"


def test_prepare_trial_routes_component_checkpoint_through_owning_project(
    monkeypatch,
) -> None:
    transitions: list[str] = []
    captured: dict = {}
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: _checkpoint_state())
    monkeypatch.setattr(
        lifecycle.workflow,
        "transition",
        lambda _kind, _project, action, **_kwargs: transitions.append(action)
        or {"workflow": {"governed": {"state": action}}},
    )

    def prepare(project_id, **kwargs):
        captured.update({"project_id": project_id, **kwargs})
        return {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate-project-1",
                "release_digest": "sha256:" + "c" * 64,
                "package_digest": "sha256:" + "d" * 64,
                "base_release": "unpublished",
                "base_release_digest": "sha256:" + "e" * 64,
            },
            "release": {
                "project_id": "semantic_ui_demo",
                "version": "0.10.4",
                "release_digest": "sha256:" + "c" * 64,
            },
            "trial_workspace": "trial://candidate-project-1",
        }

    monkeypatch.setattr(lifecycle.compositions, "prepare_candidate", prepare)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_candidate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("component-only candidate must not be used")
        ),
    )

    permission_decision = {
        "approved": True,
        "actor": "user:test",
        "approval_id": "approval:trial-project-1",
    }
    result = lifecycle.prepare_trial(
        "skill",
        "demo_metrics_skill",
        actor="builder.automation",
        idempotency_key="trial-project-1",
        publication_project_ref="project:semantic_ui_demo",
        permission_decision=permission_decision,
    )

    assert captured["project_id"] == "semantic_ui_demo"
    assert captured["source_kind"] == "skill"
    assert captured["source_name"] == "demo_metrics_skill"
    assert captured["source_revision"] == "b" * 40
    assert captured["permission_decision"] == permission_decision
    assert transitions == ["candidate_preparation_started", "candidate_prepared"]
    assert result["release"]["project_id"] == "semantic_ui_demo"


def test_prepare_trial_composes_fresh_project_candidate_when_checkpoint_replaces_old_candidate(
    monkeypatch,
) -> None:
    state = _checkpoint_state()
    state["delivery"]["replaces_candidate_id"] = "candidate-stale"
    captured: dict = {}
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)
    monkeypatch.setattr(
        lifecycle.workflow,
        "transition",
        lambda _kind, _project, action, **_kwargs: {
            "workflow": {"governed": {"state": action}}
        },
    )

    def prepare(project_id, **kwargs):
        captured.update({"project_id": project_id, **kwargs})
        return {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate-fresh",
                "release_digest": "sha256:" + "c" * 64,
                "package_digest": "sha256:" + "d" * 64,
            },
            "release": {
                "project_id": "applications",
                "version": "0.1.34",
                "release_digest": "sha256:" + "c" * 64,
            },
        }

    monkeypatch.setattr(lifecycle.compositions, "prepare_candidate", prepare)
    monkeypatch.setattr(
        lifecycle.projects,
        "prepare_rebased_candidate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("project checkpoint must be composed, not rebased standalone")
        ),
    )

    result = lifecycle.prepare_trial(
        "scenario",
        "applications",
        actor="builder.automation",
        idempotency_key="trial-project-replacement",
        publication_project_ref="project:applications",
    )

    assert captured["project_id"] == "applications"
    assert captured["source_revision"] == "b" * 40
    assert captured["change_ids"] == ["change-1"]
    assert result["candidate"]["candidate_id"] == "candidate-fresh"


@pytest.mark.parametrize("changed", [None, "status", "candidate_id", "package_digest", "release_digest"])
@pytest.mark.parametrize("project_skill", [False, True])
def test_prepare_trial_refreshes_generation_only_for_same_admitted_candidate(monkeypatch, changed, project_skill):
    from copy import deepcopy
    from adaos.sdk.builder import applications

    state = _checkpoint_state()
    state["generation"] = 1
    candidate = {
        "candidate_id": "candidate-1",
        "package_digest": "sha256:" + "c" * 64,
        "release_digest": "sha256:" + "d" * 64,
    }
    activation = {
        "activation_id": "activation-1", "data_mode": "snapshot",
        "target": {"webspace_id": "desktop", "space_kind": "workspace", "scenario_id": "example"},
    }
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *args: deepcopy(state))

    def transition(_kind, _project, action, **kwargs):
        state["generation"] += 1
        if action == "candidate_prepared":
            state["delivery"] = {"status": "trial", **candidate}
        return {"workflow": deepcopy(state)}

    def place(*args, **kwargs):
        state["generation"] += 1
        admitted_activation = {
            **activation,
            "status": "active",
            "candidate_ref": dict(candidate),
        }
        admitted_selection = {"release_digest": candidate["release_digest"]}
        if changed == "status":
            admitted_activation["status"] = "detached"
        elif changed in {"candidate_id", "package_digest", "release_digest"}:
            admitted_activation["candidate_ref"][changed] = "different"
            if changed == "release_digest":
                admitted_selection["release_digest"] = "different"
        return {
            "ok": True,
            "trial_activation": admitted_activation,
            "runtime_selection": admitted_selection,
        }

    placements = []

    def record(*args, **kwargs):
        assert kwargs["expected_generation"] == state["generation"] == 4
        assert args[2]["data_mode"] == "snapshot"
        assert args[2]["scenario_id"] == "example"
        placements.append(args[2])
        return {"workflow": deepcopy(state)}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    preparer = lifecycle.compositions if project_skill else lifecycle.projects
    monkeypatch.setattr(preparer, "prepare_candidate", lambda *args, **kwargs: {
        "ok": True, "candidate": candidate, "release": {"version": "0.2.0", "project_id": "example"},
        "trial_activation": activation,
    })
    monkeypatch.setattr(applications, "place_local_trial", place)
    monkeypatch.setattr(lifecycle.workflow, "record_project_placement", record)
    target = ("skill", "example_skill") if project_skill else ("scenario", "example")
    arguments = {"actor": "user:test", "idempotency_key": "trial",
                 "publication_project_ref": "project:example" if project_skill else None}
    if changed:
        with pytest.raises(ValueError, match="immutable identity changed"):
            lifecycle.prepare_trial(*target, **arguments)
        assert not placements
    else:
        result = lifecycle.prepare_trial(*target, **arguments)
        assert result["workflow"]["generation"] == 4
        assert len(placements) == 1


def test_publish_candidate_passes_exact_apply_evidence_to_terminal_transition(
    monkeypatch,
) -> None:
    state = {
        "automation": {"status": "completed", "head_task_id": "task-1"},
        "delivery": {
            "status": "accepted",
            "candidate_id": "candidate-1",
            "package_digest": "sha256:" + "d" * 64,
        },
    }
    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    evidence = {
        "draft_ref": {"draft_id": "candidate:candidate-1", "revision": "a" * 40},
        "validation_evidence": [{"status": "passed"}],
        "approval": {
            "approval_id": "approval-1",
            "actor_id": "user:test",
            "policy_evidence": [{"approved": True}],
        },
        "activation": {
            "operation_id": "activation-1",
            "runtime_slot": "recipes",
            "health_receipt": {"status": "healthy"},
        },
        "rollback": {
            "mode": "workspace_lock_restore",
            "operation_ref": "activation-1",
        },
    }
    monkeypatch.setattr(
        lifecycle.projects,
        "promote_candidate",
        lambda *_args, **_kwargs: {
            "ok": True,
            "version": "0.2.0",
            "release": "recipes@0.2.0",
            "apply_evidence": evidence,
        },
    )

    result = lifecycle.publish_candidate(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="publish-1",
    )

    assert [item[0] for item in transitions] == ["publication_started", "publish"]
    assert transitions[0][1]["idempotency_key"] == "publish-1:start"
    assert transitions[1][1]["idempotency_key"] == "publish-1:success"
    assert transitions[1][1]["apply_evidence"] == evidence
    assert result["workflow"]["governed"]["state"] == "publish"


def test_publish_candidate_resumes_external_promotion_without_restarting(monkeypatch) -> None:
    state = {
        "automation": {"status": "completed", "head_task_id": "task-1"},
        "delivery": {
            "status": "accepted",
            "candidate_id": "candidate-1",
            "package_digest": "sha256:" + "d" * 64,
        },
        "publication": {"status": "publishing", "candidate_id": "candidate-1"},
    }
    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "promote_candidate",
        lambda *_args, **_kwargs: {
            "ok": True,
            "status": "published",
            "version": "0.2.0",
            "release": "recipes@0.2.0",
            "apply_evidence": {"validation_evidence": [{"status": "passed"}]},
        },
    )

    result = lifecycle.publish_candidate(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="publish-1",
    )

    assert [item[0] for item in transitions] == ["publish"]
    assert transitions[0][1]["idempotency_key"] == "publish-1:success"
    assert result["workflow"]["governed"]["state"] == "publish"


def test_decide_trial_does_not_replay_accept_after_unknown_publication(monkeypatch) -> None:
    digest = "sha256:" + "d" * 64
    state = {
        "delivery": {
            "status": "unknown",
            "candidate_id": "candidate-1",
            "package_digest": digest,
        },
        "publication": {"status": "unknown", "error": "activation interrupted"},
        "governed": {"state": "reconciliation_required"},
    }
    transitions: list[str] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)
    monkeypatch.setattr(
        lifecycle.workflow,
        "transition",
        lambda *_args, **_kwargs: transitions.append("unexpected"),
    )
    monkeypatch.setattr(
        lifecycle.projects,
        "decide_candidate",
        lambda *_args, **_kwargs: {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate-1",
                "status": "accepted",
                "package_digest": digest,
            },
        },
    )

    result = lifecycle.decide_trial(
        "scenario",
        "recipes",
        accepted=True,
        actor="user:test",
        idempotency_key="accept-1",
    )

    assert result["duplicate"] is True
    assert result["workflow"] is state
    assert transitions == []


def test_publish_candidate_reconciles_unknown_promotion_before_resuming(monkeypatch) -> None:
    state = {
        "generation": 11,
        "automation": {"status": "completed", "head_task_id": "task-1"},
        "delivery": {
            "status": "unknown",
            "candidate_id": "candidate-1",
            "package_digest": "sha256:" + "d" * 64,
        },
        "publication": {"status": "unknown", "error": "admission interrupted"},
    }
    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "promote_candidate",
        lambda *_args, **_kwargs: {
            "ok": True,
            "status": "published",
            "version": "0.2.0",
            "release": "recipes@0.2.0",
            "apply_evidence": {"validation_evidence": [{"status": "passed"}]},
        },
    )

    lifecycle.publish_candidate(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="publish-1",
    )

    assert [item[0] for item in transitions] == [
        "reconcile_publication",
        "publication_started",
        "publish",
    ]
    assert transitions[0][1]["idempotency_key"] == "publish-1:reconcile:11"
    assert transitions[0][1]["evidence_refs"] == [
        "candidate:candidate-1:idempotent-promotion-resume"
    ]
    assert transitions[1][1]["idempotency_key"] == "publish-1:resume:12:start"
    assert transitions[2][1]["idempotency_key"] == "publish-1:resume:12:success"


def test_publish_candidate_resumes_reconciled_ready_attempt_with_new_key(monkeypatch) -> None:
    state = {
        "generation": 19,
        "automation": {"status": "completed", "head_task_id": "task-1"},
        "delivery": {
            "status": "accepted",
            "candidate_id": "candidate-1",
            "package_digest": "sha256:" + "d" * 64,
        },
        "publication": {
            "status": "ready",
            "reconciled_at": "2026-09-02T11:26:20+00:00",
        },
    }
    transitions: list[tuple[str, dict]] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)

    def transition(_kind, _project, action, **kwargs):
        transitions.append((action, dict(kwargs.get("metadata") or {})))
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)
    monkeypatch.setattr(
        lifecycle.projects,
        "promote_candidate",
        lambda *_args, **_kwargs: {
            "ok": True,
            "status": "published",
            "version": "0.2.0",
            "release": "recipes@0.2.0",
            "apply_evidence": {"validation_evidence": [{"status": "passed"}]},
        },
    )

    lifecycle.publish_candidate(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="publish-1",
    )

    assert [item[0] for item in transitions] == ["publication_started", "publish"]
    assert transitions[0][1]["idempotency_key"] == "publish-1:resume:19:start"
    assert transitions[1][1]["idempotency_key"] == "publish-1:resume:19:success"


def test_publish_candidate_does_not_reuse_previous_candidate_publication(monkeypatch) -> None:
    state = {
        "automation": {"status": "completed", "head_task_id": "task-2"},
        "delivery": {
            "status": "accepted",
            "candidate_id": "candidate-2",
            "package_digest": "sha256:" + "d" * 64,
        },
        "publication": {
            "status": "published",
            "release_record": {
                "candidate_id": "candidate-1",
                "package_digest": "sha256:" + "c" * 64,
            },
        },
    }
    transitions: list[str] = []
    promoted: list[str] = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)

    def transition(_kind, _project, action, **_kwargs):
        transitions.append(action)
        return {"workflow": {"governed": {"state": action}}}

    monkeypatch.setattr(lifecycle.workflow, "transition", transition)

    def promote(candidate_id, **_kwargs):
        promoted.append(candidate_id)
        return {
            "ok": True,
            "status": "published",
            "version": "0.3.0",
            "release": "recipes@0.3.0",
            "apply_evidence": {"validation_evidence": [{"status": "passed"}]},
        }

    monkeypatch.setattr(lifecycle.projects, "promote_candidate", promote)

    lifecycle.publish_candidate(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="publish-2",
    )

    assert promoted == ["candidate-2"]
    assert transitions == ["publication_started", "publish"]


def test_publish_candidate_reuses_only_exact_published_candidate(monkeypatch) -> None:
    state = {
        "automation": {"status": "completed", "head_task_id": "task-2"},
        "delivery": {
            "status": "accepted",
            "candidate_id": "candidate-2",
            "package_digest": "sha256:" + "d" * 64,
        },
        "publication": {
            "status": "published",
            "release_record": {
                "candidate_id": "candidate-2",
                "package_digest": "sha256:" + "d" * 64,
            },
        },
    }
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_args: state)
    monkeypatch.setattr(
        lifecycle.projects,
        "promote_candidate",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not promote")),
    )

    result = lifecycle.publish_candidate(
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="publish-2",
    )

    assert result["duplicate"] is True


def test_activity_dispatch_builds_implementation_brief_from_change(monkeypatch) -> None:
    captured: dict = {}
    monkeypatch.setattr(
        lifecycle.workflow,
        "get_state",
        lambda *_args: {
            "change": {
                "change_id": "change-1",
                "request": "Add a recipe search.",
                "issues": [
                    {
                        "acceptance_criteria": [
                            "Search is deterministic.",
                            "Empty results are explained.",
                        ]
                    }
                ],
            }
        },
    )

    def start(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "status": "queued"}

    monkeypatch.setattr(lifecycle.automation, "start", start)

    lifecycle.invoke_activity_command(
        "start_automation",
        "scenario",
        "recipes",
        actor="user:test",
        idempotency_key="automation-1",
        input_value={"confirmed_technical_application_id": "recipe_suite"},
        metadata={"webspace_id": "dev1"},
    )

    assert captured["change_set_id"] == "change-1"
    assert captured["webspace_id"] == "dev1"
    assert captured["confirmed_technical_application_id"] == "recipe_suite"
    assert "Add a recipe search." in captured["implementation_brief"]
    assert "Search is deterministic." in captured["implementation_brief"]


def test_activity_dispatch_infers_project_composition_for_trial(monkeypatch) -> None:
    captured: dict = {}
    sealed_evidence = {
        "ok": True,
        "status": "ready",
        "source_commit": "a" * 40,
        "regression_evidence": ["suite:checkpoint:test-report"],
        "access_matrix_evidence": ["suite:access-matrix:test_application_contract.py"],
    }

    def prepare(*args, **kwargs):
        captured["args"] = args
        captured.update(kwargs)
        return {"ok": True, "status": "trial"}

    monkeypatch.setattr(lifecycle, "prepare_trial", prepare)
    monkeypatch.setattr(
        lifecycle.automation,
        "trial_verification_evidence",
        lambda **_kwargs: sealed_evidence,
    )
    monkeypatch.setattr(
        lifecycle.compositions,
        "project_for_component",
        lambda component_ref: (
            {"ref": "project:gmail_cbs_cleanroom"}
            if component_ref == "scenario:gmail_cbs_cleanroom"
            else None
        ),
    )

    lifecycle.invoke_activity_command(
        "start_trial",
        "scenario",
        "gmail_cbs_cleanroom",
        actor="user:test",
        idempotency_key="trial-1",
        input_value={
            "webspace_id": "desktop-dev",
            "permission_decision": True,
        },
    )

    assert captured["args"] == ("scenario", "gmail_cbs_cleanroom")
    assert captured["publication_project_ref"] == "project:gmail_cbs_cleanroom"
    assert captured["source_webspace_id"] == "desktop-dev"
    assert captured["permission_decision"] is True
    assert captured["verification_evidence"] == sealed_evidence


def test_confirmed_primary_trial_dispatch_uses_application_permission_operation(monkeypatch):
    from types import SimpleNamespace
    from adaos.sdk.builder import applications
    from adaos.sdk.builder.workflow import _decision_receipt
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import verified_caller

    evidence = {"ok": True, "status": "ready", "task_id": "task.validated"}
    app = SimpleNamespace(application_id="recipe-suite", revision=3)
    captured = []
    monkeypatch.setattr(lifecycle.automation, "trial_verification_evidence", lambda **_: evidence)
    monkeypatch.setattr(lifecycle.compositions, "project_for_component", lambda _: {"ref": "project:recipes"})
    monkeypatch.setattr(applications, "_application_for_project", lambda ref: app)
    monkeypatch.setattr(applications, "_primary_scenario", lambda _: "recipes")
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(applications, "create_trial", lambda app_id, **kwargs: captured.append((app_id, kwargs)) or {
        "operation_id": "appdevop.exact", "status": "failed", "stage": "awaiting_permission",
        "result": {"ok": False, "recovery": {"action": "review_trial_permissions"},
                   "error": {"code": "trial_permission_approval_required"}}})
    monkeypatch.setattr(lifecycle, "prepare_trial", lambda *_, **__: pytest.fail("Direct lifecycle bypass"))
    with verified_caller(SubjectRef("user", "owner")):
        result = lifecycle.invoke_activity_command("start_trial", "scenario", "recipes",
            actor="transport:max:owner", idempotency_key="trial.confirmed", metadata={"webspace_id": "desktop"})
    assert captured == [("recipe-suite", {"actor_ref": "user:owner", "subnet_ref": "subnet:home",
        "capability": "applications.develop", "expected_revision": 3, "idempotency_key": "trial.confirmed",
        "source_webspace_id": "desktop", "permission_decision": None, "verification_evidence": evidence})]
    assert result["ok"] is False
    receipt = _decision_receipt({**result, "invocation": {"command": {"command_id": "start_trial"},
        "invocation_id": "invocation:1", "response_ref": {"id": "response:1"}}, "workflow": {}})
    assert receipt["status"] == "input_required"
    assert receipt["reason_code"] == "trial_permission_approval_required"


def test_activity_dispatch_preserves_expected_candidate_identity_for_publication(
    monkeypatch,
) -> None:
    captured: dict = {}
    candidate_digest = "sha256:" + "d" * 64

    def publish(*args, **kwargs):
        captured["args"] = args
        captured.update(kwargs)
        return {"ok": True, "status": "published"}

    monkeypatch.setattr(lifecycle, "publish_candidate", publish)

    lifecycle.invoke_activity_command(
        "begin_publication",
        "scenario",
        "automation_manager_prototype",
        actor="agent:codex-local-beta",
        idempotency_key="publish-1",
        input_value={
            "expected_candidate_id": "automation_manager_prototype-0-1-6-candidate",
            "expected_candidate_digest": candidate_digest,
        },
    )

    assert captured["args"] == ("scenario", "automation_manager_prototype")
    assert captured["actor"] == "agent:codex-local-beta"
    assert captured["idempotency_key"] == "publish-1"
    assert (
        captured["expected_candidate_id"]
        == "automation_manager_prototype-0-1-6-candidate"
    )
    assert captured["expected_candidate_digest"] == candidate_digest


@pytest.mark.parametrize("command", ["accept_trial", "reject_trial"])
def test_activity_decision_rejects_replaced_candidate_before_writing(command, monkeypatch):
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_: {
        "delivery": {"candidate_id": "replacement", "package_digest": "sha256:" + "b" * 64},
    })
    monkeypatch.setattr(lifecycle.projects, "decide_candidate", lambda *_a, **_kw: pytest.fail("unexpected decision"))
    with pytest.raises(ValueError, match="reviewed Candidate changed"):
        lifecycle.invoke_activity_command(command, "scenario", "recipes", actor="user:test", idempotency_key="review-1",
            input_value={"expected_candidate_id": "reviewed", "expected_candidate_digest": "sha256:" + "a" * 64})


def test_decision_for_old_candidate_cannot_advance_replacement_workflow(monkeypatch):
    states = iter([{"delivery": {"candidate_id": item, "package_digest": "sha256:" + item[0] * 64}}
                   for item in ("a-old", "b-new")])
    decisions = []
    monkeypatch.setattr(lifecycle.workflow, "get_state", lambda *_: next(states))
    monkeypatch.setattr(lifecycle.projects, "decide_candidate", lambda cid, **_: decisions.append(cid) or {})
    monkeypatch.setattr(lifecycle.workflow, "transition", lambda *_a, **_kw: pytest.fail("replacement advanced"))
    with pytest.raises(ValueError, match="decision was recorded"):
        lifecycle.decide_trial("scenario", "recipes", accepted=True, actor="user:test", idempotency_key="accept-1",
                              expected_candidate_id="a-old", expected_candidate_digest="sha256:" + "a" * 64)
    assert decisions == ["a-old"]
