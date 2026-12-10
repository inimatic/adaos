from __future__ import annotations

import json
from types import SimpleNamespace

from adaos.sdk.builder import automation
from adaos.sdk.builder import development_sessions


class _Service:
    def __init__(self, *, background: bool, status: str = "completed") -> None:
        self.background = background
        self.status = status

    def projection(self, **_kwargs):
        return {
            "ok": self.status == "completed",
            "session": {"status": self.status, "current_task_id": "task.1"},
            "automation": {"status": self.status, "task_id": "task.1"},
        }


def test_submit_forwards_selected_project_development_session(monkeypatch):
    captured = {}
    class Service:
        background = True
        def submit_turn(self, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "automation": {"status": "queued"}}
    monkeypatch.setattr(automation, "_service", lambda: Service())
    lookups = []
    def selected(webspace_id, ref):
        lookups.append((webspace_id, ref))
        return {"session": {"session_id": "new-approved-inputs"}}
    monkeypatch.setattr(development_sessions, "binding_for_selection", selected)

    automation.submit("Implement the newly selected method", object_type="scenario",
                      object_id="photos", webspace_id="desktop-owner")

    assert lookups == [("desktop-owner", "scenario:photos")]
    assert captured["development_session_id"] == "new-approved-inputs"


def test_submit_keeps_explicit_development_session(monkeypatch):
    captured = {}
    class Service:
        background = True
        def submit_turn(self, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "automation": {"status": "queued"}}
    monkeypatch.setattr(automation, "_service", lambda: Service())
    monkeypatch.setattr(development_sessions, "binding_for_selection",
                        lambda *_: (_ for _ in ()).throw(AssertionError("Explicit selection must win")))

    scope={'skill_ids':['owned'], 'reason':'Owner authorized this companion schema change',
           'source_message_ids':['user.turn']}
    automation.submit("Continue exact inputs", object_type="scenario", object_id="photos",
                      development_session_id="explicit-inputs",companion_manifest_changes=scope)

    assert captured["development_session_id"] == "explicit-inputs"
    assert captured['companion_manifest_changes']==scope


def test_submit_does_not_adopt_unrelated_host_binding(monkeypatch):
    captured = {}
    class Service:
        background = True
        def submit_turn(self, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "automation": {"status": "queued"}}
    monkeypatch.setattr(automation, "_service", lambda: Service())
    # The scope resolver rejects host bindings belonging to another Project.
    monkeypatch.setattr(development_sessions, "binding_for_selection", lambda *_: None)

    automation.submit("Continue this project", object_type="scenario", object_id="photos")

    assert captured["development_session_id"] is None


def test_preserved_validation_forwards_guarded_repair_without_model(monkeypatch):
    captured = {}
    class Service:
        def validate_preserved_candidate(self, **kwargs):
            captured.update(kwargs)
            return {"ok": True, "model_policy": "forbid"}
    monkeypatch.setattr(automation, "_service", lambda: Service())
    brief = {"repair_hints": {"structured_edits": {"operations": [{"op": "json_replace"}]}}}
    result = automation.validate_preserved_candidate(object_type="scenario", object_id="photos",
        source_task_id="task.retained", repair_brief=brief)
    assert result["model_policy"] == "forbid"
    assert captured == {"object_type": "scenario", "object_id": "photos",
                        "source_task_id": "task.retained", "repair_brief": brief}


def test_validation_retry_review_hydrates_only_the_exact_compact_failed_session(monkeypatch):
    shown = {
        "schema": "adaos.builder.automation_session_summary.v1",
        "object_type": "scenario", "object_id": "photos",
        "session_id": "automation.photos", "current_task_id": "task.retained",
        "status": "failed", "iteration": 2, "failure": {"failure_id": "failure.2"},
    }
    retained = {**shown, "last_failure": {"failure_id": "failure.2"},
                "execution_budget": {"max_wall_seconds": 600}}
    calls = []

    class Service:
        def projection(self, **kwargs):
            return {"ok": True, "session": shown, "automation": {"status": "failed"}}

        def get_session(self, kind, identity):
            calls.append(("retained", kind, identity))
            return retained

        def validation_retry_offer(self, session):
            assert session is retained
            assert session["execution_budget"]["max_wall_seconds"] == 600
            calls.append(("offer", session["current_task_id"]))
            return {"model_policy": "forbid"}

    monkeypatch.setattr(automation, "_service", lambda: Service())
    args = {"object_type": "scenario", "object_id": "photos"}
    assert "validation_retry" not in automation.get_state(**args)
    assert not calls
    reviewed = automation.get_state(**args, include_validation_retry=True)
    assert reviewed["validation_retry"] == {"model_policy": "forbid"}
    assert reviewed["session"] is shown
    assert calls == [("retained", "scenario", "photos"), ("offer", "task.retained")]

    for field, value in (
        ("current_task_id", "task.new"), ("iteration", 3),
        ("session_id", "automation.other"), ("status", "running"),
        ("last_failure", {"failure_id": "failure.replaced"}),
    ):
        prior = retained[field]
        retained[field] = value
        assert automation.get_state(**args, include_validation_retry=True)["validation_retry"] is None
        retained[field] = prior
    assert len([call for call in calls if call[0] == "offer"]) == 1


def test_start_forwards_explicit_initial_maintenance_scopes(monkeypatch):
    captured = {}
    class Service:
        background = True
        def start_from_execute(self, **kwargs):
            captured.update(kwargs)
            return {'ok': True}
    monkeypatch.setattr(automation, '_service', lambda: Service())
    ui = {'reason': 'Authorized technical correction', 'source_message_ids': ['user.turn']}
    companion = {'skill_ids': ['owned'], 'reason': 'Required manifest correction',
                 'source_message_ids': ['user.turn']}
    result = automation.start(object_type='skill', object_id='owner',
        implementation_brief='Apply the authorized correction', agent_profile={},
        ui_change_authorization=ui, companion_manifest_changes=companion)
    assert result['ok'] is True
    assert captured['ui_change_authorization'] == ui
    assert captured['companion_manifest_changes'] == companion


def test_foreground_result_returns_durable_completed_projection() -> None:
    result = automation._foreground_result(
        _Service(background=False),
        {"ok": True, "status": "automation_queued", "automation": {"status": "queued"}},
        object_type="scenario",
        object_id="recipes",
        webspace_id="desktop",
    )

    assert result["ok"] is True
    assert result["status"] == "automation_completed"
    assert result["session"]["current_task_id"] == "task.1"
    assert result["automation"]["status"] == "completed"


def test_foreground_result_surfaces_terminal_failure() -> None:
    result = automation._foreground_result(
        _Service(background=False, status="failed"),
        {"ok": True, "status": "automation_queued"},
        object_type="scenario",
        object_id="recipes",
        webspace_id="desktop",
    )

    assert result["ok"] is False
    assert result["status"] == "automation_failed"


def test_background_result_keeps_queued_acknowledgement() -> None:
    queued = {"ok": True, "status": "automation_queued"}

    assert (
        automation._foreground_result(
            _Service(background=True),
            queued,
            object_type="scenario",
            object_id="recipes",
            webspace_id="desktop",
        )
        == queued
    )


def test_foreground_questions_are_not_reported_as_execution_failure():
    class Questions(_Service):
        def projection(self, **kwargs):
            result = super().projection(**kwargs)
            result["automation"].update(status="awaiting_input", waiting_for_input=True)
            return result

    result = automation._foreground_result(
        Questions(background=False, status="failed"),
        {"ok": True},
        object_type="scenario",
        object_id="sample",
        webspace_id="desktop",
    )
    assert result["ok"] and result["status"] == "automation_awaiting_input"
    assert result["session"]["status"] == "failed"


def test_trial_verification_evidence_uses_sealed_automation_artifacts(
    monkeypatch, tmp_path
) -> None:
    task_id = "task.01TEST"
    output = tmp_path / task_id / "output"
    output.mkdir(parents=True)
    (output / "result.json").write_text(
        json.dumps(
            {
                "status": "completed",
                "commit_hash": "a" * 40,
                "tests": {"status": "passed"},
                "evidence": {
                    "schema": "adaos.skill_factory.task_evidence_manifest.v1",
                    "artifacts": [
                        {
                            "kind": "test_report",
                            "logical_path": ".adaos/tasks/test/test_report.json",
                            "digest": "sha256:" + "b" * 64,
                        },
                        {
                            "kind": "provenance",
                            "logical_path": ".adaos/tasks/test/provenance.json",
                            "digest": "sha256:" + "c" * 64,
                        },
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    (output / "test_report.json").write_text(
        json.dumps(
            {
                "status": "passed",
                "errors": [],
                "checks": [
                    {
                        "kind": "checkpoint_test_contract",
                        "path": "scenarios/roster/tests/test_application_contract.py",
                        "ok": True,
                    },
                    {
                        "kind": "checkpoint_test_contract",
                        "path": "skills/roster_skill/tests/test_behavior.py",
                        "ok": True,
                    },
                    {
                        "kind": "dependency.public_tool_effects.strict",
                        "path": "dependency:skill/roster_provider@1.0.0#sha256:exact",
                        "ok": True,
                    },
                    {
                        "kind": "shared_delivery.public_tool_effects.strict",
                        "path": "package:skill/roster_provider@1.0.0#sha256:exact",
                        "ok": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    service = _Service(background=True)
    service.runs_root = tmp_path
    service.projection = lambda **_kwargs: {
        "automation": {
            "status": "completed",
            "terminal": True,
            "task_id": task_id,
        }
    }
    monkeypatch.setattr(automation, "_service", lambda: service)

    evidence = automation.trial_verification_evidence(
        object_type="scenario",
        object_id="roster",
    )

    assert evidence["status"] == "ready"
    assert evidence["source_commit"] == "a" * 40
    assert evidence["release_scope"] == "trial"
    assert evidence["regression_evidence"] == [
        "suite:checkpoint:.adaos/tasks/test/test_report.json#" + "b" * 64
    ]
    assert evidence["access_matrix_evidence"] == [
        "suite:access-matrix:scenarios/roster/tests/test_application_contract.py"
    ]
    assert evidence["pending_action_evidence"] == [
        "suite:pending-action:skills/roster_skill/tests/test_behavior.py"
    ]
    assert evidence["disclosure_evidence"] == [
        "suite:external-effects:dependency:skill/roster_provider@1.0.0#sha256:exact"
    ]
    assert evidence["redaction_evidence"] == [
        "suite:redaction:skills/roster_skill/tests/test_behavior.py"
    ]


def test_trial_verification_evidence_uses_canonical_checkpoint_after_repair_turn(
    monkeypatch,
) -> None:
    task_id = "task.01SEALED"

    class Workflow:
        def describe(self, object_type, object_id):
            assert (object_type, object_id) == ("scenario", "roster")
            return {
                "automation": {"status": "completed", "head_task_id": task_id},
                "delivery": {
                    "status": "checkpoint",
                    "checkpoint_change_id": "change.01",
                    "package_digest": "sha256:package",
                    "source_revision": "a" * 40,
                },
            }

    class Service(_Service):
        def projection(self, **_kwargs):
            return {
                "automation": {
                    "status": "failed",
                    "terminal": True,
                    "task_id": "task.01REPAIR",
                }
            }

        def _workflow(self):
            return Workflow()

    service = Service(background=True, status="failed")
    monkeypatch.setattr(automation, "_service", lambda: service)
    captured = {}

    def sealed(_service, *, task_id, object_id):
        captured.update(task_id=task_id, object_id=object_id)
        return {"ok": True, "status": "ready"}

    monkeypatch.setattr(
        automation, "_sealed_trial_verification_evidence_for_task", sealed
    )

    evidence = automation.trial_verification_evidence(
        object_type="scenario", object_id="roster"
    )

    assert evidence == {"ok": True, "status": "ready"}
    assert captured == {"task_id": task_id, "object_id": "roster"}


def test_trial_verification_evidence_rejects_incomplete_canonical_checkpoint(
    monkeypatch,
) -> None:
    class Workflow:
        def describe(self, _object_type, _object_id):
            return {
                "automation": {
                    "status": "completed",
                    "head_task_id": "task.01SEALED",
                },
                "delivery": {
                    "status": "checkpoint",
                    "checkpoint_change_id": "change.01",
                    "package_digest": "",
                    "source_revision": "a" * 40,
                },
            }

    class Service(_Service):
        def projection(self, **_kwargs):
            return {
                "automation": {
                    "status": "failed",
                    "terminal": True,
                    "task_id": "task.01REPAIR",
                }
            }

        def _workflow(self):
            return Workflow()

    monkeypatch.setattr(
        automation, "_service", lambda: Service(background=True, status="failed")
    )

    evidence = automation.trial_verification_evidence(
        object_type="scenario", object_id="roster"
    )

    assert evidence == {
        "ok": False,
        "status": "blocked",
        "reason": "completed_automation_required",
    }


def test_trial_verification_evidence_blocks_without_access_matrix_test(
    monkeypatch, tmp_path
) -> None:
    task_id = "task.01TEST"
    output = tmp_path / task_id / "output"
    output.mkdir(parents=True)
    (output / "result.json").write_text(
        json.dumps(
            {
                "status": "completed",
                "commit_hash": "a" * 40,
                "tests": {"status": "passed"},
                "evidence": {
                    "artifacts": [
                        {
                            "kind": "test_report",
                            "logical_path": "test.json",
                            "digest": "sha256:b",
                        },
                        {
                            "kind": "provenance",
                            "logical_path": "provenance.json",
                            "digest": "sha256:c",
                        },
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (output / "test_report.json").write_text(
        json.dumps({"status": "passed", "errors": [], "checks": []}),
        encoding="utf-8",
    )
    service = _Service(background=True)
    service.runs_root = tmp_path
    service.projection = lambda **_kwargs: {
        "automation": {"status": "completed", "terminal": True, "task_id": task_id}
    }
    monkeypatch.setattr(automation, "_service", lambda: service)

    evidence = automation.trial_verification_evidence(
        object_type="scenario", object_id="roster"
    )

    assert evidence == {
        "ok": False,
        "status": "blocked",
        "reason": "access_matrix_test_missing",
        "task_id": task_id,
    }


def test_trial_verification_evidence_marks_external_effects_not_applicable(
    monkeypatch, tmp_path
) -> None:
    task_id = "task.01INTERNAL"
    run_root = tmp_path / task_id
    output = run_root / "output"
    output.mkdir(parents=True)
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (output / "result.json").write_text(
        json.dumps(
            {
                "status": "completed",
                "commit_hash": "d" * 40,
                "tests": {"status": "passed"},
                "evidence": {
                    "schema": "adaos.skill_factory.task_evidence_manifest.v1",
                    "artifacts": [
                        {
                            "kind": "test_report",
                            "logical_path": "test_report.json",
                            "digest": "sha256:" + "b" * 64,
                        },
                        {
                            "kind": "provenance",
                            "logical_path": "provenance.json",
                            "digest": "sha256:" + "c" * 64,
                        },
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    (output / "test_report.json").write_text(
        json.dumps(
            {
                "status": "passed",
                "errors": [],
                "checks": [
                    {
                        "kind": "checkpoint_test_contract",
                        "path": "scenarios/applications/tests/test_application_contract.py",
                        "ok": True,
                    },
                    {
                        "kind": "checkpoint_test_contract",
                        "path": "scenarios/applications/tests/test_behavior_contract.py",
                        "ok": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    project = {
        "components": {
            "owned": [{"ref": "scenario:applications"}],
            "dependencies": [],
        },
        "permission_profile": {"external_providers": []},
    }
    committed = {
        "projects/applications/project.yaml": json.dumps(project),
        "scenarios/applications/webui.json": "{}",
    }

    def fake_run(command, **_kwargs):
        relative = str(command[-1]).split(":", 1)[1]
        return SimpleNamespace(stdout=committed[relative])

    service = _Service(background=True)
    service.runs_root = tmp_path
    service.state_dir = tmp_path / "state"
    service.projection = lambda **_kwargs: {
        "automation": {"status": "completed", "terminal": True, "task_id": task_id}
    }
    monkeypatch.setattr(automation, "_service", lambda: service)
    monkeypatch.setattr(automation.subprocess, "run", fake_run)

    evidence = automation.trial_verification_evidence(
        object_type="scenario", object_id="applications"
    )

    assert evidence["status"] == "ready"
    assert evidence["disclosure_evidence"] == [
        "suite:external-effects:not-applicable:projects/applications/project.yaml"
    ]


def test_project_external_effect_disclosure_tracks_provider_surfaces() -> None:
    assert not automation._project_requires_external_effect_disclosure(
        {
            "components": {"owned": [{"ref": "scenario:applications"}]},
            "permission_profile": {"external_providers": []},
        }
    )
    assert automation._project_requires_external_effect_disclosure(
        {"components": {"dependencies": [{"ref": "skill:mail_provider"}]}}
    )
    assert automation._project_requires_external_effect_disclosure(
        {"permission_profile": {"external_providers": [{"id": "gmail"}]}}
    )
