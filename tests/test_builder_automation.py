from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest
import yaml

from adaos.services.builder import automation as automation_module
from adaos.services.builder.automation import (
    BuilderAutomationService,
    _UNCHANGED_RETRY_INSTRUCTION,
    _admitted_execution_budget,
    _accepted_prototype_validation_brief,
    _brief_has_structured_edits,
    _context_budget_window,
    _context_plan_failure_message,
    _context_projection_brief,
    _iteration_context_projection,
)
from adaos.services.builder.workspace import BuilderWorkspaceService
from adaos.services.context_control import ContextControlService
from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.root.service import _rewrite_skill_template_identity
from adaos.services.skill_factory_worker import CodexRunResult, LocalSkillFactoryWorker
from adaos.services.ui_capabilities import evaluate_ui_request


def test_malformed_structured_edit_is_rejected_before_session_reads_or_queueing(monkeypatch):
    service = BuilderAutomationService.__new__(BuilderAutomationService)
    monkeypatch.setattr(BuilderAutomationService, "get_session", lambda *a, **k: pytest.fail("invalid edits must not enter the pipeline"))
    brief = {"schema": "adaos.dev_ticket.autonomous_repair_brief.v1", "repair_hints": {
        "target_files": ["scenarios/demo/webui.json"], "structured_edits": {
            "schema": "adaos.builder.structured_edit_set.v1", "operations": [
                {"op": "json_replace", "path": "scenarios/demo/webui.json", "pointer": "", "expected": {}, "value": {}}]}}}
    with pytest.raises(ValueError, match="structured edit 0.*non-root RFC 6901"):
        service.submit_turn(text=json.dumps(brief), object_type="scenario", object_id="demo")


@pytest.mark.parametrize("blocked", ["not_ready", "ui", "prototype", "acceptance", "change", "archived"])
def test_qualified_data_repair_never_bypasses_existing_gates(blocked):
    calls = []
    current = {"generation": 3, "prototype": {}}
    qualification = {"ready": True, "profile": "surgical_data", "target_files": ["handlers/main.py"],
                     "acceptance_checks": ["Explicit folder consent required."]}
    if blocked == "not_ready":
        qualification["ready"] = False
    if blocked == "ui":
        qualification["profile"] = "surgical_ui"
    if blocked == "prototype":
        current["prototype"]["head_revision"] = "001"
    if blocked == "acceptance":
        current["prototype"]["acceptance_required"] = True
    if blocked == "change":
        current["change_set"] = {"status": "open", "gate": "prototype"}
    if blocked == "archived":
        current["archived"] = True
    workflow = SimpleNamespace(describe=lambda *args: current, transition=lambda *args, **kwargs: calls.append(kwargs))
    service = SimpleNamespace(_project_ref=lambda *args: args, _workflow=lambda: workflow)
    BuilderAutomationService.prepare_qualified_data_repair(service, object_type="scenario", object_id="drive",
        ticket_id="dticket.1", repair_id="repair.1", qualification=qualification, implementation_brief="Require folder consent.")
    assert calls == []


def test_qualified_data_repair_plans_bounded_change_before_admission():
    calls = []
    workflow = SimpleNamespace(describe=lambda *args: {"generation": 7, "prototype": {}},
        transition=lambda *args, **kwargs: calls.append((args, kwargs)))
    service = SimpleNamespace(_project_ref=lambda *args: args, _workflow=lambda: workflow)
    BuilderAutomationService.prepare_qualified_data_repair(service, object_type="scenario", object_id="drive",
        ticket_id="dticket.1", repair_id="repair.1", implementation_brief="Require folder consent.",
        qualification={"ready": True, "profile": "surgical_data", "target_files": ["handlers/main.py"],
                       "acceptance_checks": ["No ambient folder authority."]})
    args, kwargs = calls[0]
    assert args == ("scenario", "drive", "plan_change_set")
    assert kwargs["expected_generation"] == 7
    issue = kwargs["metadata"]["issues"][0]
    assert issue["lane"] == "automation"
    assert issue["acceptance_criteria"] == ["No ambient folder authority."]
    assert issue["source_message_ids"] == ["dticket.1"]


def _write_project_manifest(
    dev_root: Path,
    *,
    project_id: str = "recipes",
    scenario_id: str = "recipes",
    skill_ids: tuple[str, ...] = (),
    dependency_skill_ids: tuple[str, ...] = (),
) -> None:
    root = dev_root / "projects" / project_id
    root.mkdir(parents=True, exist_ok=True)
    owned = [
        {
            "ref": f"scenario:{scenario_id}",
            "role": "primary",
            "exposure": "application",
            "lifecycle": "bound",
            "relations": ["presents"],
        },
        *[
            {
                "ref": f"skill:{skill_id}",
                "role": "implementation",
                "exposure": "project_only",
                "lifecycle": "bound",
                "relations": ["realizes", "uses"],
            }
            for skill_id in skill_ids
        ],
    ]
    (root / "project.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": "adaos.project.v1",
                "kind": "project",
                "id": project_id,
                "version": "0.1.0",
                "profiles": [],
                "components": {
                    "owned": owned,
                    "dependencies": [
                        {"ref": f"skill:{skill_id}"}
                        for skill_id in dependency_skill_ids
                    ],
                },
                "entrypoints": [
                    {
                        "id": "main",
                        "presentation": f"scenario:{scenario_id}",
                        "default": True,
                        "bindings": {},
                    }
                ],
                "catalog": {
                    "title": project_id,
                    "description": "Builder automation test project.",
                    "categories": [],
                    "tags": [],
                },
                "permission_profile": {
                    "schema": "adaos.application.permission_profile.v1",
                    "required": [],
                    "optional": [],
                },
                "lifecycle": {
                    "uninstall": {
                        "components": "remove_if_unreferenced",
                        "runtime_data": "retain",
                        "source_artifacts": "retain",
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def test_retry_failed_platform_checkpoint_recovers_without_model() -> None:
    checkpoint = {
        "schema": "adaos.builder.failure_checkpoint.v1",
        "task_id": "task.platform",
        "model_policy": "forbid",
        "model_rerun_required": False,
        "recovery_command": "recover_validated_result",
        "checkpoint_digest": "sha256:" + "a" * 64,
    }
    session = {
        "status": "failed",
        "current_task_id": "task.platform",
        "last_failure": {
            "failure_class": "platform_failure",
            "details": {
                "classification": {"model_rerun_required": False},
                "checkpoint": checkpoint,
            },
        },
    }
    recovered_calls: list[tuple[str, str]] = []

    class _Service(BuilderAutomationService):
        def get_session(self, *_args):
            return session

        def refresh_session(self, value):
            return value

        def recover_validated_result(self, *, object_type, object_id):
            recovered_calls.append((object_type, object_id))
            return {"ok": True, "status": "completed"}

    service = object.__new__(_Service)

    result = service.retry_failed(object_type="scenario", object_id="recipes")

    assert recovered_calls == [("scenario", "recipes")]
    assert result["resumed_exact_checkpoint"] is True
    assert result["model_started"] is False
    assert result["checkpoint_digest"] == checkpoint["checkpoint_digest"]


@pytest.mark.parametrize("defect", [None, "wrong_task", "missing_result", "paid_retry", "missing_command"])
def test_retry_environment_interruption_can_only_resume_the_original_validated_result(defect):
    session = {"status": "failed", "current_task_id": "task.retained", "task": {"status": "completed"},
        "last_result": {"summary": "validated"}, "last_failure": {"failure_class": "environment_interruption",
            "details": {"preserved_task_id": "task.retained", "model_rerun_required": False,
                        "recovery_command": "recover_validated_result"}}}
    if defect == "wrong_task": session["last_failure"]["details"]["preserved_task_id"] = "task.other"
    if defect == "missing_result": session.pop("last_result")
    if defect == "paid_retry": session["last_failure"]["details"]["model_rerun_required"] = True
    if defect == "missing_command": session["last_failure"]["details"].pop("recovery_command")
    calls = []
    class Service(BuilderAutomationService):
        def get_session(self, *args): return session
        def refresh_session(self, value): return value
        def recover_validated_result(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True, "status": "completed"}
    service = object.__new__(Service)
    if defect:
        with pytest.raises(ValueError, match="paid retry is not permitted"):
            service.retry_failed(object_type="scenario", object_id="recipes")
        assert calls == []
    else:
        result = service.retry_failed(object_type="scenario", object_id="recipes")
        assert calls == [{"object_type": "scenario", "object_id": "recipes"}]
        assert result["resumed_environment_interruption"] and result["model_started"] is False
def _service(tmp_path: Path) -> BuilderAutomationService:
    repo_root = Path(__file__).resolve().parents[1]
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    scenario = dev_scenarios / "recipes"
    scenario.mkdir(parents=True)
    dev_skills.mkdir(parents=True)
    (scenario / "scenario.yaml").write_text(
        yaml.safe_dump(
            {"id": "recipes", "version": "0.1.0", "depends": []}, sort_keys=False
        ),
        encoding="utf-8",
    )
    (scenario / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {}}), encoding="utf-8"
    )
    _write_project_manifest(tmp_path / "dev")

    class _DeveloperService:
        def create_skill(self, name: str, template: str | None = None):
            source = (
                repo_root
                / "src"
                / "adaos"
                / "skills_templates"
                / str(template or "skill_default")
            )
            target = dev_skills / name
            shutil.copytree(source, target)
            _rewrite_skill_template_identity(target, name)
            return SimpleNamespace(path=target, name=name)

        def create_scenario(self, name: str, template: str | None = None):
            source = (
                repo_root
                / "src"
                / "adaos"
                / "scenario_templates"
                / str(template or "scenario_default")
            )
            target = dev_scenarios / name
            shutil.copytree(source, target)
            return SimpleNamespace(path=target, name=name)

    workspace_service = BuilderWorkspaceService(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        workspace_root=tmp_path / "workspace",
        skills_root=tmp_path / "workspace" / "skills",
        scenarios_root=tmp_path / "workspace" / "scenarios",
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        developer_service=_DeveloperService(),
    )

    def fake_codex(
        *,
        workspace: Path,
        prompt: str,
        output_dir: Path,
        **_governed_context,
    ) -> CodexRunResult:  # noqa: ARG001
        handler = workspace / "skills" / "recipes_skill" / "handlers" / "main.py"
        target = (
            handler
            if handler.is_file()
            else workspace / "scenarios" / "recipes" / "webui.json"
        )
        target.write_text(
            target.read_text(encoding="utf-8") + "\n",
            encoding="utf-8",
        )
        return CodexRunResult(
            returncode=0, final_message="Automation iteration completed."
        )

    def worker_factory() -> LocalSkillFactoryWorker:
        return LocalSkillFactoryWorker(
            state_dir=tmp_path / "state",
            repo_root=repo_root,
            dev_skills_root=dev_skills,
            dev_scenarios_root=dev_scenarios,
            runs_root=tmp_path / "runs",
            executor=fake_codex,
        )

    service = BuilderAutomationService(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        worker_factory=worker_factory,
        workspace_service=workspace_service,
        background=False,
        materialize_on_completion=False,
    )
    # Automation tests start from an explicitly accepted legacy prototype.
    # Strict evidence admission is exercised separately by the workflow tests.
    service._workflow().snapshot_current_prototype("scenario", "recipes")
    service._workflow().transition(
        "scenario",
        "recipes",
        "stabilize_prototype",
        metadata={"confirmed": True, "revision": "001"},
        actor="test.owner",
    )
    return service


def test_automation_resolves_project_to_its_primary_component(
    tmp_path, monkeypatch
) -> None:
    from adaos.sdk.developer import compositions

    service = _service(tmp_path)
    monkeypatch.setattr(
        compositions,
        "get",
        lambda project_id: {
            "id": project_id,
            "components": {
                "owned": [
                    {"ref": "scenario:recipes", "role": "primary"},
                    {"ref": "skill:recipes_skill", "role": "implementation"},
                ]
            },
        },
    )

    assert service._project_ref("project", "recipes_app") == ("scenario", "recipes")


def test_project_automation_requires_exact_technical_application_id_before_side_effects(
    tmp_path, monkeypatch
) -> None:
    from adaos.sdk.developer import compositions

    service = _service(tmp_path)
    monkeypatch.setattr(
        compositions,
        "get",
        lambda project_id: {
            "id": project_id,
            "ref": f"project:{project_id}",
            "components": {
                "owned": [{"ref": "scenario:recipes", "role": "primary"}]
            },
        },
    )
    monkeypatch.setattr(
        compositions,
        "ensure_owned_component",
        lambda project_id, component_ref: {
            "ok": True,
            "idempotent": True,
            "project": {"id": project_id},
            "component_ref": component_ref,
        },
    )

    with pytest.raises(ValueError, match="confirmation is required"):
        service.start_from_execute(
            object_type="project",
            object_id="recipes",
            implementation_brief="Implement the accepted mail interface.",
        )
    assert service.get_session("scenario", "recipes") is None
    assert service.factory.snapshot(include_tasks=True)["tasks"] == []

    with pytest.raises(ValueError, match="does not match"):
        service.start_from_execute(
            object_type="project",
            object_id="recipes",
            implementation_brief="Implement the accepted mail interface.",
            confirmed_technical_application_id="another_app",
        )
    assert service.get_session("scenario", "recipes") is None
    assert service.factory.snapshot(include_tasks=True)["tasks"] == []

    started = service.start_from_execute(
        object_type="project",
        object_id="recipes",
        implementation_brief="Implement the accepted mail interface.",
        confirmed_technical_application_id="recipes",
    )

    assert started["ok"] is True
    confirmation = started["session"][
        "technical_application_identity_confirmation"
    ]
    assert confirmation["technical_application_id"] == "recipes"
    assert confirmation["target_ref"] == "scenario:recipes"


def test_automation_reuses_context_scoped_workflow_service(
    tmp_path, monkeypatch
) -> None:
    from adaos.services.builder.workflow import BuilderWorkflowService

    service = _service(tmp_path)
    service.workflow_service = None
    expected = object()
    monkeypatch.setattr(
        BuilderWorkflowService,
        "from_context",
        classmethod(lambda cls: expected),
    )

    assert service._workflow() is expected
    assert service._workflow() is expected


def test_current_workflow_head_exposes_bounded_change_message_ownership(
    tmp_path,
) -> None:
    service = _service(tmp_path)

    class _Workflow:
        def describe(self, kind: str, project_id: str):
            assert (kind, project_id) == ("scenario", "recipes")
            return {
                "governed": {"state": "prototype_editing", "generation": 7},
                "prototype": {
                    "head_revision": "004",
                    "acceptance": {
                        "decision": "accepted",
                        "revision": "004",
                        "webui_digest": "sha256:webui",
                        "digest": "sha256:acceptance",
                    },
                },
                "change_set": {
                    "change_set_id": "builder_change.retry",
                    "status": "planned",
                    "source_message_ids": [
                        "m.bpackage.retry.prototype.request",
                        "",
                        *[f"m.extra.{index}" for index in range(40)],
                    ],
                },
            }

    service.workflow_service = _Workflow()

    head = service.current_workflow_head(
        object_type="scenario",
        object_id="recipes",
    )

    assert head["source_message_ids"][0] == "m.bpackage.retry.prototype.request"
    assert len(head["source_message_ids"]) == 32
    assert head["prototype_revision"] == "004"
    assert head["prototype_webui_digest"] == "sha256:webui"
    assert head["prototype_acceptance_digest"] == "sha256:acceptance"
    assert head["prototype_accepted"] is True


def test_failed_prototype_launch_releases_only_its_owned_workflow_head(
    tmp_path,
) -> None:
    service = _service(tmp_path)
    transitions: list[dict] = []

    class _Workflow:
        def describe(self, kind, project_id):
            assert (kind, project_id) == ("scenario", "recipes")
            return {
                "generation": 100,
                "governed": {"state": "prototype_editing", "generation": 8},
                "change_set": {
                    "change_set_id": "CH-package",
                    "status": "changes_requested",
                    "source_message_ids": [
                        "m.bpackage.retry.prototype.request"
                    ],
                },
            }

        def transition(self, object_type, object_id, action, **kwargs):
            transitions.append(
                {
                    "object_type": object_type,
                    "object_id": object_id,
                    "action": action,
                    **kwargs,
                }
            )
            return {"ok": True, "workflow": {"governed": {"state": "cancelled"}}}

    service.workflow_service = _Workflow()

    result = service.release_failed_prototype_launch(
        object_type="scenario",
        object_id="recipes",
        package_id="bpackage.retry",
        reason="prototype_start:ValueError",
    )

    assert result["released"] is True
    assert transitions == [
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "action": "cancel_change",
            "actor": "builder.prototype",
            "reason": "prototype_start:ValueError",
            "metadata": {
                "change_id": "CH-package",
                "originating_change_id": "CH-package",
                "package_id": "bpackage.retry",
                "source_message_id": "m.bpackage.retry.prototype.request",
                "initiated_by": "builder.prototype",
            },
            "expected_generation": 100,
        }
    ]

    transitions.clear()
    skipped = service.release_failed_prototype_launch(
        object_type="scenario",
        object_id="recipes",
        package_id="bpackage.other",
    )
    assert skipped["released"] is False
    assert transitions == []


def test_automation_attaches_created_components_to_project_authority(
    monkeypatch,
) -> None:
    from adaos.sdk.developer import compositions

    calls: list[tuple[str, str]] = []

    def ensure_owned_component(project_id, component_ref):
        calls.append((project_id, component_ref))
        return {
            "ok": True,
            "idempotent": component_ref == "scenario:recipes",
            "project": {"manifest_digest": "sha256:" + "1" * 64},
        }

    monkeypatch.setattr(
        compositions,
        "get",
        lambda project_id: {"id": project_id, "ref": f"project:{project_id}"},
    )
    monkeypatch.setattr(compositions, "ensure_owned_component", ensure_owned_component)

    result = BuilderAutomationService._ensure_project_component_ownership(
        links={"project_ref": "project:recipes_app"},
        component_refs=[
            "scenario:recipes",
            "skill:recipes_skill",
            "skill:recipes_skill",
        ],
    )

    assert calls == [
        ("recipes_app", "scenario:recipes"),
        ("recipes_app", "skill:recipes_skill"),
    ]
    assert result[0]["idempotent"] is True
    assert result[1]["idempotent"] is False


def _realize_content_artifact(
    service: BuilderAutomationService,
    task: dict,
    field: str,
) -> dict:
    artifacts = task["realize_request"]["artifacts"]
    assert field not in artifacts
    ref = artifacts[f"{field}_ref"]
    value = service._contexts().get_artifact(ref)
    assert isinstance(value, dict)
    return value


def test_execute_starts_local_automation_and_persists_session(tmp_path: Path) -> None:
    service = _service(tmp_path)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search and detail actions.",
        webspace_id="prompt-dev",
        conversation_id="conv.builder.recipes",
    )

    assert started["ok"] is True
    status = service.status(object_type="scenario", object_id="recipes")
    assert status["session"]["status"] == "completed"
    assert status["session"]["source_prototype_version"] == "UI 001"
    assert status["automation"]["source_prototype_version"] == "UI 001"
    assert (
        status["session"]["standard_prompt_version"]
        == automation_module.STANDARD_PROMPT_VERSION
    )
    assert status["session"]["created_artifacts"] == []
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == status["session"]["current_task_id"]
    )
    assert task["forge"]["base_revision"].startswith("sha256:")
    assert task["forge"]["base_revision"] == task["forge"]["source_snapshot"]["digest"]
    assert not (service.dev_skills_root / "recipes_skill").exists()
    assert status["session"]["local_run"]["events_path"].endswith("codex-live.jsonl")


def test_completed_builder_context_restores_from_cold_service(tmp_path: Path) -> None:
    first = _service(tmp_path)
    completed = first.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search and detail actions.",
        confirmed_technical_application_id="recipe_suite",
        webspace_id="prompt-dev",
        links={
            "development_ticket_id": "dticket.cold-restore",
            "development_ticket_project_ref": "project:recipe_suite",
            "development_ticket_project_id": "recipe_suite",
        },
    )
    control = completed["session"]["context_control"]
    assert control["base_compiled_context_ref"] is None
    assert control["context_margin"]["schema"] == "adaos.context.margin.v1"
    assert control["context_compaction"]["must_keep_coverage"]["complete"] is True
    first_inspection = first._contexts().inspect(control["run_ref"])

    restored_service = BuilderAutomationService(
        state_dir=first.state_dir,
        repo_root=first.repo_root,
        dev_skills_root=first.dev_skills_root,
        dev_scenarios_root=first.dev_scenarios_root,
        runs_root=first.runs_root,
        worker_factory=first.worker_factory,
        workspace_service=first.workspace_service,
        background=False,
        materialize_on_completion=False,
    )
    restored = restored_service.status(
        object_type="scenario",
        object_id="recipes",
    )["session"]
    restored_control = restored["context_control"]
    restored_inspection = restored_service._contexts().inspect(control["run_ref"])

    assert restored["status"] == "completed"
    assert restored_control["project_ref"] == "project:recipe_suite"
    assert restored_control["plan_ref"] == control["plan_ref"]
    assert restored_control["compiled_context_ref"] == control["compiled_context_ref"]
    assert (
        restored_service._contexts().get_plan(control["plan_id"])["plan_ref"]
        == (control["plan_ref"])
    )
    assert restored_inspection == first_inspection
    assert restored_inspection["receipt_count"] == 1

    continued = restored_service.submit_turn(
        text="Apply one more scoped refinement to the same Dev Ticket project.",
        object_type="scenario",
        object_id="recipes",
    )
    assert continued["status"] == "automation_queued"
    assert continued["session"]["status"] == "queued"
    continued_session = restored_service.status(
        object_type="scenario",
        object_id="recipes",
    )["session"]
    continued_control = continued_session["context_control"]
    assert continued_session["status"] == "completed"
    assert continued_session["iteration"] == 1
    assert continued_control["project_ref"] == "project:recipe_suite"
    assert continued_control["base_compiled_context_ref"] == control["compiled_context_ref"]
    assert continued_control["context_delta"] is not None
    assert continued_control["context_compaction"]["base_packet_ref"] == control["compiled_context_ref"]
    first_project_capsule = next(
        ref
        for ref in control["capsule_refs"]
        if first._contexts().get_capsule(ref)["kind"] == "project"
    )
    continued_project_capsule = next(
        ref
        for ref in continued_control["capsule_refs"]
        if restored_service._contexts().get_capsule(ref)["kind"] == "project"
    )
    assert continued_project_capsule != first_project_capsule
    assert (
        continued_control["project_context_digest"] != control["project_context_digest"]
    )
    first_task_capsule = next(
        ref
        for ref in control["capsule_refs"]
        if first._contexts().get_capsule(ref)["kind"] == "task"
    )
    continued_task_capsule = next(
        ref
        for ref in continued_control["capsule_refs"]
        if restored_service._contexts().get_capsule(ref)["kind"] == "task"
    )
    assert continued_task_capsule != first_task_capsule
    assert continued_control["run_ref"] != control["run_ref"]
    assert (
        restored_service._contexts().inspect(continued_control["run_ref"])[
            "receipt_count"
        ]
        == 1
    )


def test_related_runs_reuse_project_capsule_and_isolate_task_overlay(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    session = {
        "session_id": "automation.skill.metrics",
        "iteration": 1,
        "change_set_id": "CH-metrics",
        "links": {"development_ticket_project_ref": "project:metrics"},
    }
    packet = {
        "schema": "adaos.builder.context_packet.v1",
        "digest": "sha256:" + "1" * 64,
        "project": {"ref": "project:metrics"},
        "change": {
            "change_id": "CH-metrics",
            "status": "active",
            "issues": [],
        },
        "base": {"version": "0.1.0"},
        "artifacts": {},
        "dependencies": [],
        "allowed_paths": ["skills/metrics/"],
        "facets": {},
    }
    snapshot = {
        "digest": "sha256:" + "2" * 64,
        "created_at": "2026-09-02T00:00:00Z",
    }

    first = service._compile_iteration_context(
        session=session,
        kind="skill",
        project_id="metrics",
        context_packet=packet,
        source_snapshot=snapshot,
        implementation_brief="Repair the first ticket.",
    )
    session["iteration"] = 2
    second = service._compile_iteration_context(
        session=session,
        kind="skill",
        project_id="metrics",
        context_packet=packet,
        source_snapshot=snapshot,
        implementation_brief="Repair another related ticket.",
    )

    first_capsules = [
        service._contexts().get_capsule(ref) for ref in first["capsule_refs"]
    ]
    second_capsules = [
        service._contexts().get_capsule(ref) for ref in second["capsule_refs"]
    ]
    first_project = next(item for item in first_capsules if item["kind"] == "project")
    second_project = next(item for item in second_capsules if item["kind"] == "project")
    first_task = next(item for item in first_capsules if item["kind"] == "task")
    second_task = next(item for item in second_capsules if item["kind"] == "task")

    assert first_project["capsule_id"] == second_project["capsule_id"]
    assert first["project_context_digest"] == second["project_context_digest"]
    assert first_task["capsule_id"] != second_task["capsule_id"]
    assert "builder_context_packet" not in first_project["source_digests"]
    binding = service._contexts().get_binding(
        subject_ref="project:metrics",
        purpose="builder.automation",
        audience="builder",
    )
    assert binding["revision"] == 1


def test_session_persists_workflow_and_request_once_by_content_address(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    request = {
        "schema": "adaos.skill_factory.realize_request.v1",
        "request_id": "realize.compact",
        "payload": "request-context-" * 4_000,
    }
    request_artifact = service._contexts().put_artifact(request)
    snapshot_context = {
        "schema": "adaos.skill_factory.task_context.v1",
        "provenance": [{"kind": "legacy", "ref": "snapshot-" * 4_000}],
    }
    provenance = {
        "schema": "adaos.skill_factory.task_provenance.v1",
        "runner_version": "cold-restore-runner",
        "snapshot_refs": ["provenance-" * 4_000],
    }
    result = {
        "schema": "adaos.skill_factory.dev_result.v1",
        "status": "completed",
        "notes": ["result-context-" * 4_000],
        "provenance": provenance,
    }
    workflow = {
        "schema": "adaos.builder.workflow.v1",
        "active_phase": "automation",
        "workflow_state": "checkpoint",
        "governed": {"generation": 7},
        "change_set": {"change_set_id": "CH-compact", "status": "implemented"},
        "delivery": {
            "status": "checkpoint",
            "package_digest": "sha256:" + "a" * 64,
            "source_revision": "revision-1",
        },
        "history": ["workflow-history-" * 5_000],
    }
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.compact",
        "object_type": "skill",
        "object_id": "compact",
        "status": "completed",
        "current_task_id": "task.compact",
        "task": {
            "task_id": "task.compact",
            "status": "completed",
            "realize_request_ref": request_artifact["ref"],
            "realize_request_digest": request_artifact["digest"],
            "realize_request": request,
            "snapshot_context": snapshot_context,
            "result": result,
            "provenance": provenance,
        },
        "last_result": result,
        "completion_readiness": {
            "ok": True,
            "task_id": "task.compact",
            "workflow_checkpoint": {"ok": True, "workflow": workflow},
        },
        "updated_at": "2026-09-02T00:00:00+00:00",
    }

    service._save_session(session)

    session_path = service._session_path("skill", "compact")
    persisted = json.loads(session_path.read_text(encoding="utf-8"))
    checkpoint = persisted["completion_readiness"]["workflow_checkpoint"]
    for field in (
        "realize_request",
        "snapshot_context",
        "result",
        "provenance",
    ):
        assert field not in persisted["task"]
    assert "last_result" not in persisted
    assert persisted["last_result_ref"].startswith("artifact://context/sha256/")
    assert "workflow" not in checkpoint
    assert checkpoint["workflow_ref"].startswith("artifact://context/sha256/")
    assert checkpoint["workflow_summary"]["delivery"]["status"] == "checkpoint"
    assert session_path.stat().st_size < 15_000

    restored = service.get_session("skill", "compact")
    assert restored is not None
    assert restored["task"]["realize_request"] == request
    assert restored["task"]["snapshot_context"] == snapshot_context
    assert restored["task"]["result"] == result
    assert restored["task"]["provenance"] == provenance
    assert restored["last_result"] == result
    assert (
        restored["completion_readiness"]["workflow_checkpoint"]["workflow"] == workflow
    )


def test_compact_status_omits_private_session_payload_and_stays_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search and detail actions.",
        webspace_id="prompt-dev",
    )
    session = service.get_session("scenario", "recipes")
    assert session is not None
    session["large_private_diagnostic"] = "x" * 2_000_000
    service._save_session(session)
    summary_path = service._compact_status_path("scenario", "recipes")
    assert summary_path.is_file()

    monkeypatch.setattr(
        BuilderAutomationService,
        "get_session",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("terminal compact status must not load the full session")
        ),
    )

    status = service.status(
        object_type="scenario",
        object_id="recipes",
        include_session=False,
    )

    assert status["detail_available"] is True
    assert status["session"]["schema"] == "adaos.builder.automation_session_summary.v1"
    assert status["session"]["task_history"]["count"] == 1
    assert "large_private_diagnostic" not in status["session"]
    assert "implementation_brief" not in status["session"]
    assert len(json.dumps(status, ensure_ascii=False).encode("utf-8")) < 32 * 1024


def test_legacy_compact_status_has_only_observed_stages_of_its_task(tmp_path: Path) -> None:
    service = _service(tmp_path)
    path = service._session_path("scenario", "recipes")
    compact = service._compact_status_path("scenario", "recipes")
    path.parent.mkdir(parents=True, exist_ok=True)
    task = {"task_id": "task.1", "status": "completed", "attempts": 1,
            "created_at": "2026-01-01T10:00:00Z", "assigned_at": "2026-01-01T10:00:02Z"}
    identity = {"object_type": "scenario", "object_id": "recipes", "session_id": "automation.scenario.recipes"}
    path.write_text(json.dumps({**identity, "current_task_id": "task.1", "task": task}), encoding="utf-8")
    compact.write_text(json.dumps({"session": {"current_task_id": "task.1"}}), encoding="utf-8")
    def observed():
        return service._read_compact_status("scenario", "recipes")["session"]["execution_stages"]
    first = observed()
    assert first[0]["elapsed_ms"] == 2000
    first.clear()
    assert [row["stage"] for row in observed()] == ["queued", "assigned"]
    path.write_text(json.dumps({**identity, "current_task_id": "task.2", "task": task}), encoding="utf-8")
    assert observed() == []


def test_dev_ticket_repair_projects_minimal_diff_constraints(tmp_path: Path) -> None:
    service = _service(tmp_path)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=json.dumps(
            {
                "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "ticket_id": "dticket.demo",
                "summary": "Repair only the scoped issue.",
                "repair_hints": {
                    "profile": "surgical_ui",
                    "target_files": [
                        "scenarios/recipes/webui.json",
                        "scenarios/recipes/tests/test_webui.py",
                    ],
                    "target_refs": ["widget:metrics-table.title"],
                    "acceptance_checks": ["The visible title is Live metrics."],
                    "max_changed_files": 2,
                    "requires_root_mcp": False,
                },
            }
        ),
        confirmed_technical_application_id="recipe_suite",
        links={
            "development_ticket_id": "dticket.demo",
            "development_ticket_project_ref": "project:recipe_suite",
            "development_ticket_project_id": "recipe_suite",
        },
        execution_budget={"max_wall_seconds": 300, "max_tokens": 20000},
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )
    constraints = task["realize_request"]["constraints"]
    assert constraints["mode"] == "dev_ticket_repair"
    assert constraints["minimal_diff"] is True
    assert constraints["preserve_declarative_manifests"] is True
    assert constraints["must_update_manifest"] is False
    assert constraints["repair_profile"] == "surgical_ui"
    assert constraints["max_changed_files"] == 2
    assert task["realize_request"]["mcp"] == {
        "enabled": True,
        "requested_scope": ["requirement_spec", "development_tickets"],
    }
    context_control = started["session"]["context_control"]
    assert context_control["model_call_expected"] is True
    assert context_control["required_estimated_tokens"] < 4_000
    plan = service._contexts().get_plan(context_control["plan_id"])
    assert "project:recipe_suite" in plan["subject_refs"]
    assert "project:recipes" not in plan["subject_refs"]
    inspection = service._contexts().inspect(context_control["run_ref"])
    assert inspection["receipt_count"] == 1
    receipt = inspection["receipts"][0]
    assert receipt["subject_refs"] == [
        context_control["run_ref"],
        "project:recipe_suite",
    ]
    assert {item["layer"] for item in receipt["layer_usage"]} == {
        "stable_prefix",
        "task_context",
        "model_projection",
    }
    # A fake executor produced no observed tool events; task count is not tool
    # use, and missing telemetry must not be presented as a successful read.
    assert receipt["tool_boundary_count"] == 0
    project_capsules = service._contexts().list_capsules(
        subject_ref="project:recipe_suite"
    )
    assert project_capsules[0]["subject_refs"] == [
        "project:recipe_suite",
        "scenario:recipes",
    ]
    compact = service.compact_session(started["session"])
    assert compact["links"]["development_ticket_project_ref"] == "project:recipe_suite"
    prompt = (
        tmp_path / "runs" / started["session"]["current_task_id"] / "input" / "task.md"
    ).read_text(encoding="utf-8")
    assert "AdaOS bounded surgical UI repair" in prompt
    assert "widget:metrics-table.title" in prompt
    assert "Governed Development Session inputs" not in prompt


def test_dev_ticket_repair_with_root_mcp_admits_sdk_metadata_and_bound_validation(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=json.dumps(
            {
                "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "ticket_id": "dticket.root-data",
                "summary": "Show the bound subnet node identity.",
                "repair_hints": {
                    "profile": "subnet_data_integration",
                    "target_files": ["scenarios/recipes/webui.json"],
                    "target_refs": ["node:current"],
                    "acceptance_checks": ["The bound node identity is visible."],
                    "max_changed_files": 1,
                    "requires_root_mcp": True,
                },
            }
        ),
        confirmed_technical_application_id="recipe_suite",
        links={
            "development_ticket_id": "dticket.root-data",
            "development_ticket_project_ref": "project:recipe_suite",
            "development_ticket_project_id": "recipe_suite",
            "subnet_id": "sn_demo",
        },
        execution_budget={"max_wall_seconds": 300, "max_tokens": 20000},
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )

    assert task["realize_request"]["mcp"] == {
        "enabled": True,
        "requested_scope": [
            "requirement_spec",
            "staging_validation",
            "runtime_diagnostics",
            "development_tickets",
        ],
        "subnet_id": "sn_demo",
        "bound_target_id": "hub:sn_demo",
    }


def test_automation_diagnostics_are_project_addressed_and_paginated(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.diagnostics",
        "task": {"task_id": "task.diagnostics"},
    }
    service._save_session(session)
    output = tmp_path / "runs" / "task.diagnostics" / "output"
    output.mkdir(parents=True)
    (output / "codex-live.stderr.log").write_text(
        "noise\nERROR first\ncontext\nerror second\n",
        encoding="utf-8",
    )

    first = service.diagnostics(
        object_type="scenario",
        object_id="recipes",
        stream="stderr",
        query="error",
        page_size=1,
    )
    search = first["content_search"]
    assert first["available"] is True
    assert [item["text"] for item in search["matches"]] == ["error second"]
    assert search["next_cursor"]
    assert all("path" not in item for item in search["matches"])

    second = service.diagnostics(
        object_type="scenario",
        object_id="recipes",
        stream="stderr",
        query="error",
        cursor=search["next_cursor"],
        page_size=1,
    )
    assert [item["text"] for item in second["content_search"]["matches"]] == [
        "ERROR first"
    ]

    with pytest.raises(ValueError, match="diagnostic_stream_invalid"):
        service.diagnostics(
            object_type="scenario",
            object_id="recipes",
            stream="../../private",
        )


def test_builder_adapts_inferred_context_budget_for_required_capsules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    original_plan = ContextControlService.plan
    requested_budgets: list[int] = []

    def plan_with_first_pass_budget_miss(
        context_service: ContextControlService,
        request: dict,
    ) -> dict:
        planned = original_plan(context_service, request)
        requested_budgets.append(int(request["token_budget"]))
        if len(requested_budgets) == 1:
            required_tokens = max(
                9_000,
                int(planned.get("required_estimated_tokens") or 0),
            )
            return {
                **planned,
                "status": "insufficient",
                "required_estimated_tokens": required_tokens,
                "omitted_required_refs": ["capsule:required-task"],
            }
        return planned

    monkeypatch.setattr(ContextControlService, "plan", plan_with_first_pass_budget_miss)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Apply one bounded label refinement.",
        execution_budget={
            "max_model_tokens": 12_000,
            "token_budget_metric": "fresh_plus_output",
        },
    )

    control = started["session"]["context_control"]
    assert requested_budgets[0] == 8_000
    assert len(requested_budgets) == 2
    assert 8_000 < requested_budgets[1] <= 10_800
    assert control["initial_token_budget"] == 8_000
    assert control["token_budget"] == requested_budgets[1]
    assert control["token_budget_adapted"] is True


def test_builder_execution_budget_defaults_to_fresh_tokens_with_aggregate_guard() -> (
    None
):
    admitted = _admitted_execution_budget({"max_model_tokens": 200_000})

    assert admitted is not None
    assert admitted["token_budget_metric"] == "fresh_plus_output"
    assert admitted["max_billable_tokens"] == 3_200_000
    explicit = _admitted_execution_budget(
        {
            "max_model_tokens": 200_000,
            "max_billable_tokens": 300_000,
            "token_budget_metric": "model_tokens",
        }
    )
    assert explicit is not None
    assert explicit["token_budget_metric"] == "model_tokens"
    assert explicit["max_billable_tokens"] == 300_000


@pytest.mark.parametrize(
    ("used_tokens", "stage", "admitted"),
    [
        (6_999, "normal", True),
        (7_000, "observe", True),
        (8_500, "deterministic_trim", True),
        (9_200, "model_compact", True),
        (9_700, "reserve", False),
    ],
)
def test_builder_context_margin_uses_release_thresholds(
    used_tokens: int,
    stage: str,
    admitted: bool,
) -> None:
    margin = automation_module._context_margin_envelope(
        used_tokens=used_tokens,
        capacity_tokens=10_000,
        model_call_expected=True,
    )

    assert margin["pressure"]["stage"] == stage
    assert margin["new_tool_call_admitted"] is admitted
    assert sum(margin["envelopes"].values()) == 10_000
    assert margin["reserve_floor_tokens"] == 1_800


def test_prototype_execution_budget_has_room_for_full_manifest_revisions() -> None:
    default = automation_module._prototype_execution_budget(None)

    assert default == {
        "schema": "adaos.builder.execution_budget.v1",
        "source": "builder.prototype.default",
        "max_context_tokens": 1_000_000,
        "max_wall_seconds": 21_600,
        "max_attempts": 64,
        "max_human_interventions": 16,
        "max_changed_files": 512,
        "token_budget_metric": "fresh_plus_output",
    }
    assert automation_module._prototype_execution_budget({}) == default
    explicit = {"max_model_tokens": 3_000_000, "max_wall_seconds": 12_000}
    assert automation_module._prototype_execution_budget(explicit) == explicit


def test_followup_restores_default_budget_for_legacy_session(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    legacy = service.get_session("scenario", "recipes")
    assert legacy is not None
    legacy.pop("execution_budget", None)
    service._save_session(legacy)

    followed = service.submit_turn(
        text="Continue the same accepted implementation.",
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
    )

    expected = automation_module._prototype_execution_budget(None)
    assert followed["session"]["execution_budget"] == expected
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )
    assert task["max_attempts"] == expected["max_attempts"]
    assert task["timeout_seconds"] == expected["max_wall_seconds"]
    assert task["realize_request"]["artifacts"]["execution_budget"] == expected


def test_followup_retires_legacy_prototype_token_caps(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    legacy = service.get_session("scenario", "recipes")
    assert legacy is not None
    legacy["execution_budget"] = {
        "schema": "adaos.builder.execution_budget.v1",
        "source": "builder.prototype.default",
        "max_model_tokens": 20_000_000,
        "max_billable_tokens": 320_000_000,
        "max_context_tokens": 32_000,
        "max_wall_seconds": 21_600,
        "max_attempts": 64,
        "max_human_interventions": 16,
        "max_changed_files": 512,
        "token_budget_metric": "fresh_plus_output",
    }
    service._save_session(legacy)

    followed = service.submit_turn(
        text="Continue without the retired Builder token caps.",
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
    )

    expected = automation_module._prototype_execution_budget(None)
    assert followed["session"]["execution_budget"] == expected
    assert "max_model_tokens" not in expected
    assert "max_billable_tokens" not in expected
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )
    assert task["realize_request"]["artifacts"]["execution_budget"] == expected


def test_normal_followup_does_not_inherit_cancelled_prototype_derivation(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    service.start_from_execute(object_type="scenario", object_id="recipes",
        implementation_brief="Implement recipe search.")
    stale = service.get_session("scenario", "recipes")
    stale["pending_workflow_transition"] = "return_to_prototype"
    service._save_session(stale)
    # This is the already rehydrated failed/cancelled session entering submit.
    monkeypatch.setattr(BuilderAutomationService, "refresh_session", lambda self, value: dict(value))
    followed = service.submit_turn(text="Implement the newly accepted runtime interface.",
        object_type="scenario", object_id="recipes")
    assert not followed["session"].get("pending_workflow_transition")
    task = service.factory.read_task(followed["session"]["current_task_id"])
    assert not task["realize_request"]["artifacts"].get("workflow_transition")


def test_explicit_context_budget_is_a_hard_limit_with_diagnostics() -> None:
    assert _context_budget_window(
        {"max_model_tokens": 12_000, "max_context_tokens": 8_000}
    ) == (8_000, 8_000, True)

    message = _context_plan_failure_message(
        {
            "token_budget": 8_000,
            "required_estimated_tokens": 9_000,
            "omitted_required_refs": ["capsule:required-task"],
            "denied": [],
            "unavailable": [],
        },
        budget_ceiling=8_000,
    )

    assert "required_tokens=9000" in message
    assert "budget_ceiling=8000" in message
    assert "omitted_required=capsule:required-task" in message


def test_deterministic_execution_context_budget_is_independent_of_model_budget() -> (
    None
):
    execution_budget = {
        "max_model_tokens": 4_000,
        "token_budget_metric": "fresh_plus_output",
    }

    assert _context_budget_window(execution_budget) == (2_976, 2_976, False)
    assert _context_budget_window(
        execution_budget,
        model_call_expected=False,
    ) == (16_000, 32_000, False)
    assert _context_budget_window(
        {**execution_budget, "max_context_tokens": 8_000},
        model_call_expected=False,
    ) == (8_000, 8_000, True)


def test_unqualified_dev_ticket_defaults_to_project_batch_repair(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=json.dumps(
            {
                "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "ticket_id": "dticket.unqualified",
                "summary": "Expose a small validation marker.",
            }
        ),
        links={"development_ticket_id": "dticket.unqualified"},
        execution_budget={"max_wall_seconds": 300, "max_tokens": 12000},
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )
    request = task["realize_request"]
    assert request["constraints"]["repair_profile"] == "project_batch"
    assert request["artifacts"]["repair_hints"]["profile"] == "project_batch"
    prompt = (
        tmp_path / "runs" / started["session"]["current_task_id"] / "input" / "task.md"
    ).read_text(encoding="utf-8")
    assert "AdaOS bounded Dev Ticket repair" in prompt
    # Keep the repair entry point compact while allowing the mandatory
    # governed-contract and read-only input indexes to remain explicit.
    assert len(prompt.encode("utf-8")) < 16_000


def test_dev_ticket_repair_canonicalizes_component_relative_structured_paths(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=json.dumps(
            {
                "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "ticket_id": "dticket.relative-path",
                "repair_hints": {
                    "profile": "surgical_ui",
                    "target_files": ["webui.json"],
                    "structured_edits": {
                        "schema": "adaos.builder.structured_edit_set.v1",
                        "operations": [
                            {
                                "op": "replace_text",
                                "path": "webui.json",
                                "old": "Old title",
                                "new": "New title",
                                "expected_count": 1,
                            }
                        ],
                    },
                },
            }
        ),
        links={"development_ticket_id": "dticket.relative-path"},
        execution_budget={"max_wall_seconds": 300, "max_model_tokens": 4_000},
    )

    context_control = started["session"]["context_control"]
    assert context_control["model_call_expected"] is False
    assert context_control["context_budget_source"] == "deterministic_execution"
    assert context_control["initial_token_budget"] == 16_000
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )
    artifacts = task["realize_request"]["artifacts"]
    expected_path = "scenarios/recipes/webui.json"
    assert task["realize_request"]["constraints"]["exact_changed_paths"] == [
        expected_path
    ]
    assert artifacts["repair_hints"]["target_files"] == [expected_path]
    assert (
        artifacts["repair_hints"]["structured_edits"]["operations"][0]["path"]
        == expected_path
    )


def test_package_dev_ticket_followup_retains_bounded_repair_envelope(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_package_brief.v1",
            "package_id": "bpackage.demo",
            "ticket_id": "dticket.demo",
            "ticket_ids": ["dticket.demo", "dticket.second"],
            "repair_hints": {
                "profile": "project_batch",
                "target_files": ["scenario.yaml", "webui.json"],
                "max_changed_files": 2,
            },
        }
    )
    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=brief,
        links={
            "development_ticket_id": "dticket.demo",
            "development_ticket_ids": ["dticket.demo", "dticket.second"],
            "builder_package_id": "bpackage.demo",
        },
        execution_budget={"max_wall_seconds": 300, "max_model_tokens": 4_000},
    )
    session = dict(started["session"])
    session["iteration"] = 1
    session["change_id"] = "builder_change_package_followup"

    followed = service._submit(session, iteration_instruction=brief)

    request = followed["task"]["realize_request"]
    assert request["constraints"] == {
        "no_external_api": True,
        "no_secrets": True,
        "must_add_tests": True,
        "must_update_manifest": False,
        "local_process_debug": True,
        "mode": "dev_ticket_repair",
        "minimal_diff": True,
        "preserve_declarative_manifests": True,
        "repair_profile": "project_batch",
        "exact_changed_paths": [
            "scenarios/recipes/scenario.yaml",
            "scenarios/recipes/webui.json",
        ],
        "max_changed_files": 2,
    }
    assert request["artifacts"]["repair_hints"]["target_files"] == [
        "scenarios/recipes/scenario.yaml",
        "scenarios/recipes/webui.json",
    ]


def test_structured_edit_brief_does_not_require_external_ticket_link(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=json.dumps(
            {
                "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "ticket_id": "builder.internal.manifest-repair",
                "repair_hints": {
                    "profile": "surgical_data",
                    "target_files": ["scenario.yaml"],
                    "structured_edits": {
                        "schema": "adaos.builder.structured_edit_set.v1",
                        "operations": [
                            {
                                "op": "replace_text",
                                "path": "scenario.yaml",
                                "old": "version: 0.1.0",
                                "new": "version: 0.1.1",
                                "expected_count": 1,
                            }
                        ],
                    },
                },
            }
        ),
        execution_budget={"max_wall_seconds": 300, "max_model_tokens": 4_000},
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )
    assert task["realize_request"]["constraints"]["mode"] == "dev_ticket_repair"
    assert task["realize_request"]["constraints"]["exact_changed_paths"] == [
        "scenarios/recipes/scenario.yaml"
    ]
    assert (
        task["realize_request"]["artifacts"]["repair_hints"]["structured_edits"][
            "operations"
        ][0]["path"]
        == "scenarios/recipes/scenario.yaml"
    )


def test_large_dev_ticket_brief_uses_bounded_workflow_projection(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    brief_payload = {
        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
        "ticket_id": "dticket.large",
        "summary": "Rename one visible section heading.",
        "target": {"object_type": "scenario", "object_id": "recipes"},
        "component_ref": "scenario:recipes.controls",
        "repair_hints": {
            "profile": "surgical_ui",
            "target_files": [
                f"scenarios/recipes/path-{index}.json" for index in range(30)
            ],
            "target_refs": [
                f"view:recipes.section-{index}.title" for index in range(30)
            ],
            "acceptance_checks": [
                "The exact heading is changed and behavior is preserved. " * 12
            ]
            * 12,
        },
        "guardrails": ["Do not change unrelated behavior. " * 20] * 20,
    }
    brief = json.dumps(brief_payload)
    assert len(brief) > 4000

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=brief,
        links={"development_ticket_id": "dticket.large"},
    )

    assert started["ok"] is True
    session = started["session"]
    assert session["implementation_brief"] == brief
    workflow = service._workflow().describe("scenario", "recipes")
    request = workflow["change_set"]["request"]
    assert len(request) <= 3800
    projected = json.loads(request)
    assert projected["summary"] == "Rename one visible section heading."
    assert projected["ticket_id"] == "dticket.large"
    assert projected["brief_digest"].startswith("sha256:")


def test_long_plain_brief_keeps_all_instructions_outside_bounded_scope(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(BuilderAutomationService, "_launch_worker", lambda *args: None)
    brief = (
        "Implement the accepted interface.\n"
        + "Preserve existing behavior and verify it.\n" * 140
        + "FINAL_REQUIREMENT_DO_NOT_DROP"
    )
    result = service.start_from_execute(
        object_type="scenario", object_id="recipes", implementation_brief=brief
    )
    assert result["ok"]
    assert result["session"]["implementation_brief"] == brief
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == result["session"]["current_task_id"]
    )
    request = service._contexts().get_artifact(task["realize_request_ref"])
    assert request["source"]["text"] == brief
    assert request["artifacts"]["implementation_brief"] == brief
    projected = json.loads(automation_module._workflow_request_projection(brief))
    assert len(automation_module._workflow_request_projection(brief)) < 4000
    assert projected["summary_only"] is True
    assert (
        projected["brief_digest"]
        == "sha256:" + hashlib.sha256(brief.encode()).hexdigest()
    )


def test_terminal_skill_candidate_runtime_release_is_exact_and_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation_candidate",
            "object_type": "skill",
            "object_id": "candidate_skill",
            "development_session_id": "dev_candidate_01",
            "status": "completed",
            "updated_at": "2026-08-20T00:00:00+00:00",
        }
    )
    calls: list[str] = []

    def cleanup(skill_id: str) -> dict[str, object]:
        calls.append(skill_id)
        return {
            "runtime_existed": True,
            "runtime_removed": True,
            "purged_data": True,
        }

    monkeypatch.setattr(automation_module, "_cleanup_dev_skill_runtime", cleanup)

    released = service.release_candidate_runtime(
        object_type="skill",
        object_id="candidate_skill",
        development_session_id="dev_candidate_01",
    )
    repeated = service.release_candidate_runtime(
        object_type="skill",
        object_id="candidate_skill",
        development_session_id="dev_candidate_01",
    )

    assert released["ok"] is True
    assert released["idempotent"] is False
    assert repeated["idempotent"] is True
    assert calls == ["candidate_skill"]
    persisted = service.get_session("skill", "candidate_skill")
    assert persisted is not None
    assert persisted["runtime_release"]["development_session_id"] == "dev_candidate_01"
    assert persisted["runtime_release"]["status"] == "released"


def test_terminal_candidate_native_runtime_cleanup_is_durable_and_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation_candidate",
            "object_type": "skill",
            "object_id": "candidate_skill",
            "development_session_id": "dev_candidate_01",
            "status": "completed",
            "updated_at": "2026-08-20T00:00:00+00:00",
        }
    )
    outcomes: list[str] = ["locked", "released"]

    def cleanup(_skill_id: str) -> dict[str, object]:
        outcome = outcomes.pop(0)
        if outcome == "locked":
            raise PermissionError(13, "native DLL is still mapped")
        return {
            "runtime_existed": True,
            "runtime_removed": True,
            "purged_data": True,
        }

    monkeypatch.setattr(automation_module, "_cleanup_dev_skill_runtime", cleanup)

    pending = service.release_candidate_runtime(
        object_type="skill",
        object_id="candidate_skill",
        development_session_id="dev_candidate_01",
    )
    released = service.release_candidate_runtime(
        object_type="skill",
        object_id="candidate_skill",
        development_session_id="dev_candidate_01",
    )
    repeated = service.release_candidate_runtime(
        object_type="skill",
        object_id="candidate_skill",
        development_session_id="dev_candidate_01",
    )

    assert pending["ok"] is True
    assert pending["cleanup_pending"] is True
    assert pending["runtime_release"]["status"] == "cleanup_pending"
    assert pending["runtime_release"]["pending_reason"] == (
        "native_module_mapped_by_runtime_process"
    )
    assert released["runtime_release"]["status"] == "released"
    assert released["runtime_release"]["cleanup_attempts"] == 2
    assert repeated["idempotent"] is True
    assert outcomes == []


def test_terminal_candidate_release_preserves_runtime_diagnostics_as_builder_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation_candidate",
            "object_type": "skill",
            "object_id": "candidate_skill",
            "development_session_id": "dev_candidate_01",
            "status": "failed",
            "updated_at": "2026-08-20T00:00:00+00:00",
        }
    )
    runtime_root = service.dev_skills_root / ".runtime" / "candidate_skill"
    diagnostic = runtime_root / "diagnostics" / "candidate-tests" / "pytest.log"
    diagnostic.parent.mkdir(parents=True)
    diagnostic.write_text("one failed\n", encoding="utf-8")

    def cleanup(skill_id: str) -> dict[str, object]:
        assert skill_id == "candidate_skill"
        shutil.rmtree(runtime_root)
        return {
            "runtime_existed": True,
            "runtime_removed": True,
            "purged_data": True,
        }

    monkeypatch.setattr(automation_module, "_cleanup_dev_skill_runtime", cleanup)

    released = service.release_candidate_runtime(
        object_type="skill",
        object_id="candidate_skill",
        development_session_id="dev_candidate_01",
    )

    receipt = released["runtime_release"]
    evidence = receipt["diagnostics"]
    archived = Path(evidence["root"]) / "candidate-tests" / "pytest.log"
    assert runtime_root.exists() is False
    assert archived.read_text(encoding="utf-8") == "one failed\n"
    assert evidence["schema"] == "adaos.builder.runtime_diagnostics.v1"
    assert evidence["file_count"] == 1
    assert evidence["bytes"] == archived.stat().st_size
    assert evidence["files"][0]["path"] == "candidate-tests/pytest.log"
    assert evidence["files"][0]["digest"].startswith("sha256:")
    assert evidence["digest"].startswith("sha256:")


@pytest.mark.parametrize(
    ("status", "development_session_id", "error"),
    [
        ("in_progress", "dev_candidate_01", "only after terminal"),
        ("completed", "dev_other", "does not match"),
    ],
)
def test_candidate_runtime_release_rejects_unsafe_lifecycle_state(
    tmp_path: Path,
    status: str,
    development_session_id: str,
    error: str,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation_candidate",
            "object_type": "skill",
            "object_id": "candidate_skill",
            "development_session_id": "dev_candidate_01",
            "status": status,
            "updated_at": "2026-08-20T00:00:00+00:00",
        }
    )

    with pytest.raises(ValueError, match=error):
        service.release_candidate_runtime(
            object_type="skill",
            object_id="candidate_skill",
            development_session_id=development_session_id,
        )


def test_automation_materializes_governed_development_session_inputs(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    artifact_root = tmp_path / "admitted-artifacts"
    artifact_root.mkdir()
    (artifact_root / "notebook.ipynb").write_text("{}", encoding="utf-8")
    session_id = "dev_recipes_calibration"
    session_root = service.state_dir / "builder" / "development_sessions" / session_id
    instruction_root = session_root / "instructions"
    instruction_root.mkdir(parents=True)
    review = instruction_root / "reviewed_prose.md"
    review.write_text("Notebook results are exploratory only.\n", encoding="utf-8")
    review_digest = "sha256:" + hashlib.sha256(review.read_bytes()).hexdigest()
    session = {
        "schema": "adaos.builder.development_session.v1",
        "session_id": session_id,
        "project_ref": "project:recipe_program",
        "base_release": None,
        "focus": {"ref": "scenario:recipes"},
        "targets": {
            "primary": [
                {
                    "ref": "scenario:recipes",
                    "access": "read-write",
                    "context": "full",
                    "source_path": str(service.dev_scenarios_root / "recipes"),
                }
            ],
            "secondary": [],
        },
        "context_members": [],
        "artifact_inputs": [
            {
                "ref": "artifact://skill/source_direction/part0",
                "access": "read-only",
                "manifest_digest": "sha256:" + "1" * 64,
                "root_path": str(artifact_root),
                "audience": "research.calibration.c1_reviewed_prose",
                "context_digest": "sha256:" + "2" * 64,
            }
        ],
        "instruction_inputs": [
            {
                "ref": f"instruction://builder/{session_id}/reviewed_prose",
                "kind": "reviewed_prose",
                "access": "read-only",
                "media_type": "text/markdown",
                "digest_mode": "bytes",
                "content_digest": review_digest,
                "path": str(review),
            }
        ],
        "scratch": {
            "owner": "session",
            "access": "read-write",
            "path": str(session_root / "scratch"),
        },
        "handoff": {
            "automation_brief_digest": "sha256:" + "3" * 64,
            "research_prototype_digest": "sha256:" + "4" * 64,
            "artifact_manifest_digests": ["sha256:" + "1" * 64],
            "request": "Implement the frozen calibration request.",
            "execution_budget": {
                "budget_view": "fixed_downstream",
                "max_wall_seconds": 7200,
                "max_model_tokens": 80000,
                "max_attempts": 1,
                "max_human_interventions": 0,
            },
            "agent_profile": {
                "provider": "openai-codex-cli",
                "model": "gpt-5.4",
                "reasoning_effort": "high",
                "tool_profile": "adaos-local-bounded-v1",
            },
            "prohibited_actions": ["Do not inspect undeclared evaluator material."],
        },
        "status": "ready",
        "created_at": "2026-08-18T00:00:00Z",
        "created_by": "skill:research_calibration_runner_skill",
    }
    (session_root / "session.json").write_text(
        json.dumps(session, ensure_ascii=False), encoding="utf-8"
    )

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the frozen calibration request.",
        development_session_id=session_id,
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )
    receipt = _realize_content_artifact(service, task, "development_context")
    assert receipt["session_id"] == session_id
    assert receipt["request"] == "Implement the frozen calibration request."
    assert receipt["execution_budget"]["max_model_tokens"] == 80000
    assert receipt["agent_profile"]["reasoning_effort"] == "high"
    assert receipt["artifact_inputs"][0]["path"].startswith(".adaos_context/")
    assert receipt["instruction_inputs"][0]["content_digest"] == review_digest
    assert (
        task["realize_request"]["links"]["development_context_digest"]
        == receipt["digest"]
    )
    assert task["timeout_seconds"] == 7200
    assert task["max_attempts"] == 1
    assert (
        task["realize_request"]["artifacts"]["execution_budget"]["budget_view"]
        == "fixed_downstream"
    )
    assert task["realize_request"]["artifacts"]["agent_profile"]["model"] == "gpt-5.4"
    plan = service._contexts().get_plan(
        started["session"]["context_control"]["plan_id"]
    )
    assert "project:recipe_program" in plan["subject_refs"]
    assert f"development-session:{session_id}" in plan["subject_refs"]
    assert "project:recipes" not in plan["subject_refs"]
    control = started["session"]["context_control"]
    assert control["development_session_ref"] == f"development-session:{session_id}"
    development_capsule = service._contexts().get_capsule(
        control["development_session_capsule_ref"]
    )
    assert development_capsule["kind"] == "development_session"
    capsule_content = service._contexts().get_artifact(
        development_capsule["artifact_ref"]
    )
    canonical_ref = capsule_content["index"][0]["ref"]
    cold_contexts = ContextControlService(state_dir=service.state_dir)
    assert cold_contexts.get_artifact(canonical_ref) == session
    inspection = cold_contexts.inspect(control["run_ref"])
    assert inspection["receipts"][0]["subject_refs"] == [
        control["run_ref"],
        f"development-session:{session_id}",
        "project:recipe_program",
    ]
    attachments = task["forge"]["source_snapshot"]["attachments"]
    assert {item["name"] for item in attachments} >= {
        "development_artifact_00",
        "development_instructions",
    }
    prompt = (
        tmp_path / "runs" / started["session"]["current_task_id"] / "input" / "task.md"
    ).read_text(encoding="utf-8")
    assert "Governed Development Session inputs" in prompt
    assert (
        ".adaos_context/dev_recipes_calibration/instructions/reviewed_prose.md"
        in prompt
    )


@pytest.mark.parametrize("deterministic_delta", [False, True])
def test_terminal_followup_rebinds_to_new_digest_verified_development_session(
    tmp_path: Path,
    deterministic_delta: bool,
) -> None:
    service = _service(tmp_path)

    def write_session(session_id: str, brief_digest: str) -> None:
        root = service.state_dir / "builder" / "development_sessions" / session_id
        instructions = root / "instructions"
        instructions.mkdir(parents=True)
        artifact_root = tmp_path / "artifacts" / session_id
        artifact_root.mkdir(parents=True)
        artifact_digest = "sha256:" + "3" * 64
        brief = {
            "schema": "adaos.research.automation_brief.v1",
            "digest": brief_digest,
            "objective": f"Implement {brief_digest}",
        }
        brief_path = instructions / "automation_brief.json"
        brief_path.write_text(json.dumps(brief), encoding="utf-8")
        content_digest = automation_module._canonical_digest(brief)
        session = {
            "schema": "adaos.builder.development_session.v1",
            "session_id": session_id,
            "project_ref": "project:recipes",
            "base_release": None,
            "focus": {"ref": "scenario:recipes"},
            "targets": {
                "primary": [
                    {
                        "ref": "scenario:recipes",
                        "access": "read-write",
                        "context": "full",
                        "source_path": str(service.dev_scenarios_root / "recipes"),
                    }
                ],
                "secondary": [],
            },
            "context_members": [],
            "artifact_inputs": [
                {
                    "ref": f"artifact://skill/source/{session_id}",
                    "access": "read-only",
                    "manifest_digest": artifact_digest,
                    "root_path": str(artifact_root),
                }
            ],
            "instruction_inputs": [
                {
                    "ref": f"instruction://builder/{session_id}/automation_brief",
                    "kind": "automation_brief",
                    "access": "read-only",
                    "media_type": "application/json",
                    "digest_mode": "canonical-json",
                    "content_digest": content_digest,
                    "path": str(brief_path),
                }
            ],
            "scratch": {
                "owner": "session",
                "access": "read-write",
                "path": str(root / "scratch"),
            },
            "handoff": {
                "automation_brief_digest": brief_digest,
                "research_prototype_digest": "sha256:" + "4" * 64,
                "artifact_manifest_digests": [artifact_digest],
                "request": "Implement the exact admitted brief.",
                "prohibited_actions": [],
            },
            "status": "ready",
            "created_at": "2026-08-20T00:00:00Z",
            "created_by": "skill:test",
        }
        (root / "session.json").write_text(json.dumps(session), encoding="utf-8")

    first_id = "dev_recipes_first"
    second_id = "dev_recipes_recompiled"
    first_digest = "sha256:" + "1" * 64
    second_digest = "sha256:" + "2" * 64
    write_session(first_id, first_digest)
    write_session(second_id, second_digest)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=json.dumps({"digest": first_digest}),
        development_session_id=first_id,
    )

    delta = json.dumps({
        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
        "repair_hints": {"profile": "surgical_ui", "target_files": ["webui.json"],
            "structured_edits": {"schema": "adaos.builder.structured_edit_set.v1",
                "operations": [{"op": "replace_text", "path": "webui.json",
                    "old": "Old title", "new": "New title", "expected_count": 1}]}}})
    followed = service.submit_turn(
        text=delta if deterministic_delta else "Rebase to the newly compiled exact Development Session.",
        object_type="scenario",
        object_id="recipes",
        development_session_id=second_id,
    )

    session = followed["session"]
    assert session["development_session_id"] == second_id
    assert json.loads(session["implementation_brief"])["digest"] == second_digest
    assert (
        session["development_session_history"][-1]["development_session_id"] == first_id
    )
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == session["current_task_id"]
    )
    assert task["realize_request"]["links"]["development_session_id"] == second_id
    assert (
        _realize_content_artifact(service, task, "development_context")["session_id"]
        == second_id
    )
    executable = json.loads(task["realize_request"]["artifacts"]["implementation_brief"])
    if deterministic_delta:
        assert executable == json.loads(delta)
        assert task["realize_request"]["constraints"]["mode"] == "dev_ticket_repair"
        assert task["realize_request"]["artifacts"]["repair_hints"]["structured_edits"]["operations"][0]["path"] == "scenarios/recipes/webui.json"
        assert session["context_control"]["model_call_expected"] is False
    else:
        assert executable["digest"] == second_digest


@pytest.mark.parametrize("explicit,forbid,expected", [(True,False,"resume_preserved_candidate"),
    (False,False,"validate_preserved_candidate"),(True,True,"validate_preserved_candidate")])
def test_explicit_ui_delta_resumes_implementation_without_changing_candidate_authority(explicit, forbid, expected):
    checkpoint={"mode":"validate_preserved_candidate","source_task_id":"exact-task",
                "failure_id":"exact-failure","continuation_contract":{"digest":"contract"}}
    if forbid: checkpoint["model_policy"]="forbid"
    result=automation_module._checkpoint_for_ui_delta(checkpoint,explicit_ui_delta=explicit)
    assert result["mode"]==expected
    assert {k:v for k,v in result.items() if k not in {"mode", "source_continuation_contract"}}=={k:v for k,v in checkpoint.items() if k!="mode"}
    if expected == "resume_preserved_candidate":
        assert result["source_continuation_contract"] == checkpoint["continuation_contract"]
        assert result["source_continuation_contract"] is not checkpoint["continuation_contract"]
    else:
        assert "source_continuation_contract" not in result
    assert checkpoint["mode"]=="validate_preserved_candidate"


def test_ui_delta_does_not_replace_an_existing_source_contract():
    checkpoint = {"mode": "validate_preserved_candidate", "continuation_contract": {"digest": "current"},
                  "source_continuation_contract": {"digest": "pinned-source"}}
    result = automation_module._checkpoint_for_ui_delta(checkpoint, explicit_ui_delta=True)
    assert result["source_continuation_contract"] == {"digest": "pinned-source"}
    assert checkpoint["mode"] == "validate_preserved_candidate"


@pytest.mark.parametrize("mode", ["resume_materialized_candidate", "validate_preserved_candidate", "resume_preserved_candidate"])
def test_rebinding_context_invalidates_only_the_pending_materialization_checkpoint(mode):
    checkpoint = {"source_task_id": "old-task", "mode": mode}
    session = {"object_type": "scenario", "object_id": "recipes",
               "development_session_id": "old-context", "implementation_brief": "old brief",
               "pending_continuation_checkpoint": checkpoint, "task_history": ["old-task"]}
    reads = []
    service = SimpleNamespace(_development_instruction=lambda identity, **kwargs:
                             reads.append((identity, kwargs)) or ({"request": "new brief"}, Path("instruction.json")))
    assert BuilderAutomationService._rebind_development_session(
        service, session, development_session_id="new-context")
    assert reads == [("new-context", {"target_ref": "scenario:recipes", "kind": "automation_brief"})]
    assert ("pending_continuation_checkpoint" in session) == (mode == "resume_preserved_candidate")
    assert session["task_history"] == ["old-task"]
    session["pending_continuation_checkpoint"] = checkpoint
    assert not BuilderAutomationService._rebind_development_session(
        service, session, development_session_id="new-context")
    assert session["pending_continuation_checkpoint"] == checkpoint


def test_automation_projects_declared_and_observed_execution_budget(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "run"
    runtime_root = run_root / "runtime"
    runtime_root.mkdir(parents=True)
    journal = runtime_root / "codex-events.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 1200,
                    "cached_input_tokens": 300,
                    "output_tokens": 400,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (runtime_root / "codex-events-repair-1.jsonl").write_text(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 200,
                    "cached_input_tokens": 100,
                    "output_tokens": 50,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session = {
        "status": "completed",
        "created_at": "2026-08-18T00:00:00Z",
        "task": {
            "created_at": "2026-08-18T00:00:00Z",
            "assigned_at": "2026-08-18T00:00:10Z",
            "updated_at": "2026-08-18T00:01:10Z",
            "realize_request": {
                "artifacts": {
                    "execution_budget": {
                        "budget_view": "fixed_downstream",
                        "max_wall_seconds": 7200,
                        "max_model_tokens": 80000,
                        "max_attempts": 1,
                        "max_human_interventions": 0,
                    }
                }
            },
        },
        "local_run": {"path": str(run_root), "events_path": str(journal)},
    }

    projected = BuilderAutomationService.project_session(session)

    assert projected["budget_usage"]["declared"]["max_model_tokens"] == 80000
    assert projected["budget_usage"]["observed"]["model_tokens"] == 1850
    assert projected["budget_usage"]["observed"]["cached_input_tokens"] == 400
    assert projected["budget_usage"]["observed"]["attempts"] == 2
    assert projected["budget_usage"]["observed"]["wall_seconds"] == 60.0
    assert projected["budget_usage"]["observed"]["terminal"] is True
    assert projected["budget_usage"]["status"] == "within_budget"
    assert projected["budget_usage"]["overrun_tokens"] == 0
    assert projected["created_at"] == "2026-08-18T00:00:00Z"


def test_automation_budget_projection_marks_legacy_max_tokens_overrun(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "run"
    runtime_root = run_root / "runtime"
    runtime_root.mkdir(parents=True)
    journal = runtime_root / "codex-events.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 600,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session = {
        "status": "completed",
        "task": {
            "assigned_at": "2026-08-18T00:00:00Z",
            "updated_at": "2026-08-18T00:00:30Z",
            "realize_request": {
                "artifacts": {
                    "execution_budget": {
                        "max_tokens": 1000,
                        "max_wall_seconds": 300,
                    }
                }
            },
        },
        "local_run": {"path": str(run_root), "events_path": str(journal)},
    }

    projected = BuilderAutomationService.project_session(session)

    assert projected["budget_usage"]["status"] == "exceeded"
    assert projected["budget_usage"]["overrun_tokens"] == 800


def test_automation_budget_projection_uses_fresh_plus_output_metric(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "run"
    runtime_root = run_root / "runtime"
    runtime_root.mkdir(parents=True)
    journal = runtime_root / "codex-events.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 46_600,
                    "cached_input_tokens": 40_192,
                    "output_tokens": 427,
                    "reasoning_output_tokens": 183,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session = {
        "status": "completed",
        "task": {
            "assigned_at": "2026-09-01T23:00:00Z",
            "updated_at": "2026-09-01T23:01:00Z",
            "realize_request": {
                "artifacts": {
                    "execution_budget": {
                        "max_model_tokens": 12_000,
                        "token_budget_metric": "fresh_plus_output",
                    }
                }
            },
        },
        "local_run": {"path": str(run_root), "events_path": str(journal)},
    }

    projected = BuilderAutomationService.project_session(session)

    observed = projected["budget_usage"]["observed"]
    assert observed["model_tokens"] == 47_027
    assert observed["reasoning_tokens"] == 183
    assert observed["budget_metric"] == "fresh_plus_output"
    assert observed["budget_tokens"] == 6_835
    assert projected["budget_usage"]["status"] == "within_budget"
    assert projected["budget_usage"]["overrun_tokens"] == 0
    assert projected["budget_usage"]["billable_limit_tokens"] == 200_000
    assert projected["budget_usage"]["billable_status"] == "within_budget"


def test_terminal_codex_usage_is_reported_once_with_provider_counts(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    contexts = service._contexts()
    capsule = contexts.register_capsule(
        {
            "kind": "task",
            "subject_refs": ["builder-run:usage-test"],
            "authority_ref": "change:usage-test",
            "trust_class": "validated",
            "sensitivity": "workspace",
            "license": "internal",
            "retention_class": "episodic_run",
            "summary": "usage attribution test",
        }
    )
    contexts.bind_subject(
        subject_ref="builder-run:usage-test",
        capsule_id=capsule["capsule_id"],
        purpose="builder.automation",
        audience="builder",
    )
    resolution = contexts.resolve(
        {
            "subject_refs": ["builder-run:usage-test"],
            "purpose": "builder.automation",
            "audience": "builder",
        }
    )
    plan = contexts.plan({"resolution": resolution, "token_budget": 1_000})
    calls: list[dict] = []
    service.codex_usage_reporter = lambda event: (
        calls.append(dict(event))
        or {
            "ok": True,
            "duplicate": False,
            "event": {"event_id": "codex_usage_task_1"},
        }
    )
    run_root = tmp_path / "run"
    runtime_root = run_root / "runtime"
    runtime_root.mkdir(parents=True)
    (runtime_root / "codex-execution-profile.json").write_text(
        json.dumps({"model": "gpt-5.4", "model_source": "explicit_cli"}),
        encoding="utf-8",
    )
    journal = runtime_root / "codex-events.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 1200,
                    "cached_input_tokens": 300,
                    "output_tokens": 400,
                    "reasoning_tokens": 80,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.1",
        "iteration": 0,
        "updated_at": "2026-08-29T06:00:00+00:00",
        "local_run": {"path": str(run_root), "events_path": str(journal)},
        "context_control": {
            "run_ref": "builder-run:usage-test",
            "project_ref": "project:recipe_suite",
            "plan_ref": plan["plan_ref"],
            "selected_refs": [capsule["capsule_id"]],
        },
    }

    first = service._report_terminal_codex_usage(session, task_status="failed")
    second = service._report_terminal_codex_usage(first, task_status="failed")
    stale_stage = service._report_terminal_codex_usage(session, task_status="failed")

    assert len(calls) == 1
    assert calls[0]["status"] == "failed"
    assert calls[0]["model"] == "gpt-5.4"
    assert calls[0]["total_tokens"] == 1600
    assert calls[0]["reasoning_tokens"] == 80
    assert calls[0]["idempotency_key"].endswith(":task.1:codex-usage:v1")
    assert calls[0]["application_id"] == "recipe_suite"
    assert calls[0]["application_type"] == "project"
    assert calls[0]["project_ref"] == "project:recipe_suite"
    assert calls[0]["builder_session_id"] == "automation.scenario.recipes"
    assert calls[0]["builder_task_id"] == "task.1"
    assert calls[0]["builder_iteration"] == 0
    assert second["codex_usage_accounting"]["status"] == "reported"
    assert second["codex_usage_accounting"]["total_tokens"] == 1600
    assert second["codex_usage_accounting"]["model_tokens"] == 1600
    assert second["codex_usage_accounting"]["billable_tokens"] == 1600
    assert second["codex_usage_accounting"]["application_id"] == "recipe_suite"
    assert second["codex_usage_accounting"]["builder_iteration"] == 0
    assert stale_stage["codex_usage_accounting"] == second["codex_usage_accounting"]
    attribution = second["context_attribution_receipt"]
    assert attribution["status"] == "recorded"
    assert attribution["usage"]["provider_input_tokens"] == 1200
    assert attribution["usage"]["cached_input_tokens"] == 300
    assert attribution["usage"]["fresh_plus_output"] == 1300
    inspection = contexts.inspect("builder-run:usage-test")
    assert inspection["receipt_count"] == 1
    assert inspection["receipts"][0]["subject_refs"] == [
        "builder-run:usage-test",
        "project:recipe_suite",
    ]


def test_preserved_candidate_budget_projection_is_not_applicable() -> None:
    task = {
        "assigned_at": "2026-09-01T23:00:00Z",
        "updated_at": "2026-09-01T23:01:00Z",
        "realize_request": {
            "artifacts": {
                "execution_budget": {
                    "max_model_tokens": 12_000,
                    "token_budget_metric": "fresh_plus_output",
                },
                "continuation_checkpoint": {
                    "mode": "validate_preserved_candidate",
                    "source_task_id": "task.source",
                },
            }
        },
    }

    projected = BuilderAutomationService._budget_usage_projection(
        status="completed",
        task=task,
        local_run={},
    )

    assert projected is not None
    assert projected["observed"]["budget_tokens"] == 0
    assert projected["status"] == "not_applicable"


def test_compact_persisted_status_retains_budget_trial_and_unique_usage(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    receipt = {
        "schema": "adaos.builder.codex_usage_receipt.v1",
        "task_id": "task.compact",
        "status": "reported",
        "accuracy": "exact",
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "model_tokens": 0,
        "total_tokens": 0,
        "billable_tokens": 0,
        "idempotency_key": "builder:compact:usage:v1",
        "root_event_id": "codex_usage_compact",
        "execution_strategy": "structured_edits",
    }
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.demo",
        "object_type": "skill",
        "object_id": "demo",
        "status": "completed",
        "current_task_id": "task.compact",
        "task_history": ["task.compact"],
        "iteration": 1,
        "webspace_id": "desktop",
        "created_at": "2026-09-02T00:00:00Z",
        "updated_at": "2026-09-02T00:01:00Z",
        "execution_budget": {
            "max_model_tokens": 4_000,
            "token_budget_metric": "fresh_plus_output",
            "max_billable_tokens": 32_000,
        },
        "task": {
            "task_id": "task.compact",
            "assigned_at": "2026-09-02T00:00:00Z",
            "updated_at": "2026-09-02T00:01:00Z",
            "realize_request": {
                "schema": "adaos.builder.realize_request.v1",
                "artifacts": {
                    "execution_budget": {
                        "max_model_tokens": 4_000,
                        "token_budget_metric": "fresh_plus_output",
                        "max_billable_tokens": 32_000,
                    },
                    "structured_edits": [{"path": "skills/demo/webui.json"}],
                },
            },
        },
        "codex_usage_accounting": receipt,
        "codex_usage_history": [receipt],
        "completion_readiness": {
            "ok": True,
            "task_id": "task.compact",
            "checks": [],
            "aprobation": {
                "ok": True,
                "mode": "trial",
                "trial": {
                    "candidate_id": "candidate.demo",
                    "candidate_digest": "sha256:demo",
                    "version": "1.2.3",
                    "status": "trial",
                },
            },
        },
    }

    service._save_session(session)
    summary = json.loads(
        service._compact_status_path("skill", "demo").read_text(encoding="utf-8")
    )

    assert (
        summary["automation"]["budget_usage"]["declared"]["max_model_tokens"] == 4_000
    )
    assert summary["automation"]["budget_usage"]["observed"]["model_tokens"] == 0
    assert summary["automation"]["budget_usage"]["status"] == "not_applicable"
    assert summary["automation"]["budget_usage"]["billable_status"] == "not_applicable"
    assert summary["session"]["completion"]["trial"] == {
        "ok": True,
        "mode": "trial",
        "candidate_id": "candidate.demo",
        "candidate_digest": "sha256:demo",
        "version": "1.2.3",
        "status": "trial",
    }
    assert summary["session"]["usage"]["receipt_count"] == 1


def test_terminal_codex_usage_missing_journal_is_unavailable_not_zero(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.codex_usage_reporter = lambda _event: pytest.fail(
        "empty usage must not be reported"
    )
    session = {
        "session_id": "automation.skill.direction",
        "object_type": "skill",
        "object_id": "direction",
        "current_task_id": "task.empty",
        "local_run": {"path": str(tmp_path / "missing")},
    }

    result = service._report_terminal_codex_usage(session, task_status="completed")

    assert result["codex_usage_accounting"]["status"] == "unavailable"
    assert result["codex_usage_accounting"]["total_tokens"] is None


def test_terminal_codex_usage_marks_preserved_candidate_validation_as_exact_zero(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []
    service.codex_usage_reporter = lambda event: (
        calls.append(dict(event))
        or {
            "ok": True,
            "duplicate": False,
            "event": {"event_id": "codex_usage_zero"},
        }
    )
    session = {
        "session_id": "automation.skill.demo",
        "object_type": "skill",
        "object_id": "demo",
        "current_task_id": "task.finalizer",
        "local_run": {"path": str(tmp_path / "missing")},
        "continuation_history": [
            {
                "mode": "validate_preserved_candidate",
                "source_task_id": "task.source",
                "resumed_by_task_id": "task.finalizer",
            }
        ],
    }

    result = service._report_terminal_codex_usage(session, task_status="completed")

    receipt = result["codex_usage_accounting"]
    assert receipt["status"] == "reported"
    assert receipt["accuracy"] == "exact"
    assert receipt["total_tokens"] == 0
    assert receipt["billable_tokens"] == 0
    assert receipt["root_event_id"] == "codex_usage_zero"
    assert len(calls) == 1
    assert calls[0]["idempotency_key"] == receipt["idempotency_key"]
    assert calls[0]["run_id"] == "task.finalizer"
    assert calls[0]["project_id"] == "demo"
    assert calls[0]["metering_disposition"] == "zero_model"
    assert calls[0]["total_tokens"] == 0
    assert calls[0]["billable_tokens"] == 0
    assert calls[0]["note"] == (
        "builder_status=completed; deterministic_strategy=preserved_candidate"
    )
    assert result["codex_usage_history"] == [receipt]
    assert result["updated_at"]


def test_terminal_codex_usage_marks_structured_edits_as_exact_zero(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []
    service.codex_usage_reporter = lambda event: (
        calls.append(dict(event))
        or {
            "ok": True,
            "duplicate": False,
            "event": {"event_id": "codex_usage_structured_zero"},
        }
    )
    session = {
        "session_id": "automation.skill.demo",
        "object_type": "skill",
        "object_id": "demo",
        "current_task_id": "task.structured",
        "local_run": {"path": str(tmp_path / "missing")},
        "last_result": {
            "execution_strategy": "structured_edits",
            "provenance": {"execution_strategy": "structured_edits"},
        },
    }

    result = service._report_terminal_codex_usage(session, task_status="completed")

    receipt = result["codex_usage_accounting"]
    assert receipt["status"] == "reported"
    assert receipt["execution_strategy"] == "structured_edits"
    assert receipt["total_tokens"] == 0
    assert receipt["billable_tokens"] == 0
    assert receipt["root_event_id"] == "codex_usage_structured_zero"
    assert len(calls) == 1
    assert calls[0]["idempotency_key"] == receipt["idempotency_key"]
    assert calls[0]["run_id"] == "task.structured"
    assert calls[0]["metering_disposition"] == "zero_model"
    assert calls[0]["total_tokens"] == 0
    assert calls[0]["billable_tokens"] == 0
    assert calls[0]["note"] == (
        "builder_status=completed; deterministic_strategy=structured_edits"
    )
    assert calls[0]["project_id"] == "demo"


def test_terminal_codex_usage_marks_validation_only_as_exact_zero(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []
    service.codex_usage_reporter = lambda event: (
        calls.append(dict(event))
        or {
            "ok": True,
            "duplicate": False,
            "event": {"event_id": "codex_usage_validation_zero"},
        }
    )
    session = {
        "session_id": "automation.skill.demo",
        "object_type": "skill",
        "object_id": "demo",
        "current_task_id": "task.validation-only",
        "local_run": {"path": str(tmp_path / "missing")},
        "last_result": {
            "execution_strategy": "validation_only",
            "provenance": {"execution_strategy": "validation_only"},
        },
    }

    result = service._report_terminal_codex_usage(session, task_status="completed")

    receipt = result["codex_usage_accounting"]
    assert receipt["status"] == "reported"
    assert receipt["execution_strategy"] == "validation_only"
    assert receipt["total_tokens"] == 0
    assert receipt["root_event_id"] == "codex_usage_validation_zero"
    assert calls[0]["metering_disposition"] == "zero_model"
    assert calls[0]["note"] == (
        "builder_status=completed; deterministic_strategy=validation_only"
    )


def test_structured_edit_brief_supersedes_failed_model_continuation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "repair_hints": {
                "structured_edits": {
                    "schema": "adaos.builder.structured_edits.v1",
                    "operations": [
                        {
                            "operation": "replace_text",
                            "path": "skills/demo/webui.json",
                            "old": "Selected metric trend",
                            "new": "Current metric trend",
                            "expected_count": 2,
                        }
                    ],
                }
            },
        }
    )

    assert _brief_has_structured_edits(brief) is True
    assert _brief_has_structured_edits("Implement the requested change.") is False
    assert (
        _brief_has_structured_edits(
            json.dumps({"repair_hints": {"structured_edits": {"operations": []}}})
        )
        is False
    )

    service = _service(tmp_path)
    monkeypatch.setattr(
        BuilderAutomationService,
        "_budget_continuation_checkpoint",
        lambda _service, _session: {"mode": "validate_preserved_candidate"},
    )
    assert (
        service._qualified_continuation_checkpoint({"implementation_brief": brief})
        is None
    )
    assert service._qualified_continuation_checkpoint(
        {"implementation_brief": "Implement the requested change."}
    ) == {"mode": "validate_preserved_candidate"}

    assert service._qualified_continuation_checkpoint(
        {
            "implementation_brief": brief,
            "last_execution_brief": "Implement the current Applications phase.",
        }
    ) == {"mode": "validate_preserved_candidate"}

    monkeypatch.setattr(
        BuilderAutomationService,
        "_budget_continuation_checkpoint",
        lambda _service, _session: {
            "mode": "validate_preserved_candidate",
            "reason": "validation_scope_requalified_after_guard",
        },
    )
    assert service._qualified_continuation_checkpoint(
        {"implementation_brief": brief, "last_execution_brief": brief}
    ) == {
        "mode": "validate_preserved_candidate",
        "reason": "validation_scope_requalified_after_guard",
    }


def test_structured_edit_context_projection_keeps_authority_without_prompt_payload() -> (
    None
):
    brief = json.dumps(
        {
            "ticket_id": "dticket.demo",
            "repair_hints": {
                "profile": "surgical_ui",
                "target_files": ["skills/demo/webui.json"],
                "target_refs": ["widget:chart.title"],
                "acceptance_checks": ["The title is Current metric trend."],
                "structured_edits": {
                    "schema": "adaos.builder.structured_edit_set.v1",
                    "operations": [
                        {
                            "op": "replace_text",
                            "path": "skills/demo/webui.json",
                            "old": "Selected metric trend",
                            "new": "Current metric trend",
                            "expected_count": 2,
                        }
                    ],
                },
            },
        }
    )

    projection = _iteration_context_projection(
        {"digest": "sha256:packet", "large_payload": "x" * 100_000},
        implementation_brief=brief,
        packet_ref="artifact://context/sha256/packet",
        packet_digest="sha256:packet",
        kind="skill",
        project_id="demo",
    )

    assert projection["schema"] == "adaos.builder.deterministic_context_projection.v1"
    assert projection["context_packet"]["ref"] == "artifact://context/sha256/packet"
    assert projection["repair"]["operation_count"] == 1
    assert projection["authority"]["execution_strategy"] == "structured_edits"
    assert "large_payload" not in projection
    assert len(json.dumps(projection).encode("utf-8")) < 2_000
    assert (
        _context_projection_brief(
            {"implementation_brief": brief},
            "Resume the requalified repair from its candidate.",
        )
        == "Resume the requalified repair from its candidate."
    )
    assert (
        _context_projection_brief(
            {"implementation_brief": "General project brief."},
            "Apply the next iteration.",
        )
        == "Apply the next iteration."
    )


def test_model_context_projection_keeps_large_compiler_facets_lazy() -> None:
    projection = _iteration_context_projection(
        {
            "schema": "adaos.builder.context_packet.v1",
            "digest": "sha256:packet",
            "facets": {
                "ui_capabilities": {
                    "status": "present",
                    "catalog_ref": "abi:ui.capability_catalog.v1.json",
                    "items": [{"id": "item", "contract": "x" * 5000}],
                }
            },
        },
        implementation_brief="Apply the accepted implementation.",
        packet_ref="artifact://context/sha256/packet",
        packet_digest="sha256:packet",
        kind="scenario",
        project_id="demo",
    )

    facet = projection["facets"]["ui_capabilities"]
    assert facet["status"] == "present"
    assert facet["content_counts"]["items"] == 1
    assert facet["compiler_view"]["digest"].startswith("sha256:")
    assert "items" not in facet
    assert len(json.dumps(projection).encode("utf-8")) < 2_000


def test_structured_repair_context_retains_prototype_handoff_identity():
    accepted = {"acceptance_id": "accepted:008", "revision": "008", "digest": "sha256:a",
                "webui_digest": "sha256:b", "change_id": "change.demo",
                "automation_requirements": [{"requirement_ref": "mask.reassembly"}]}
    projection = _iteration_context_projection(
        {"artifacts": {"prototype": {"acceptance": accepted}}, "large_payload": "x" * 100000},
        implementation_brief=json.dumps({"repair_hints": {"structured_edits": {
            "schema": "adaos.builder.structured_edit_set.v1", "operations": [{"op": "json_replace"}]}}}),
        packet_ref="artifact://packet", packet_digest="sha256:packet", kind="scenario", project_id="demo")
    actual = projection["artifacts"]["prototype"]["acceptance"]
    assert {key: actual[key] for key in accepted} == accepted
    assert "large_payload" not in projection


def test_canonical_repair_path_preserves_project_owned_paths() -> None:
    assert (
        automation_module._canonical_repair_path(
            "projects/web_desktop/tests/test_contract.py",
            kind="scenario",
            object_id="web_desktop",
        )
        == "projects/web_desktop/tests/test_contract.py"
    )


def test_validation_only_context_projection_keeps_hash_guard_without_prompt_payload() -> (
    None
):
    brief = json.dumps(
        {
            "ticket_id": "dticket.validation",
            "repair_hints": {
                "profile": "surgical_data",
                "validation_only": True,
                "target_files": ["skills/demo/handlers/main.py"],
                "target_refs": ["skill:demo"],
                "acceptance_checks": ["The prepared source passes validation."],
                "source_preconditions": [
                    {
                        "path": "skills/demo/handlers/main.py",
                        "sha256": "sha256:" + "a" * 64,
                        "size": 42,
                    }
                ],
            },
        }
    )

    projection = _iteration_context_projection(
        {"digest": "sha256:packet", "large_payload": "x" * 100_000},
        implementation_brief=brief,
        packet_ref="artifact://context/sha256/packet",
        packet_digest="sha256:packet",
        kind="skill",
        project_id="demo",
    )

    assert projection["schema"] == "adaos.builder.deterministic_context_projection.v1"
    assert projection["authority"]["execution_strategy"] == "validation_only"
    assert projection["repair"]["source_precondition_count"] == 1
    assert projection["repair"]["operation_count"] == 0
    assert "large_payload" not in projection
    assert (
        _context_projection_brief(
            {"implementation_brief": brief},
            "Do more work.",
        )
        == "Do more work."
    )


@pytest.mark.parametrize("pending_prototype", [False, True])
def test_qualified_validation_only_ticket_does_not_require_prototype_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pending_prototype: bool,
) -> None:
    service = _service(tmp_path)
    workflow = service._workflow()
    if pending_prototype:
        workflow.transition(
            "scenario", "recipes", "plan_change_set",
            actor="builder", reason="Work on the Prototype",
            metadata={
                "change_set_id": "CH-draft",
                "request": "Draft a new interface.",
                "issues": [{
                    "issue_id": "draft",
                    "title": "Draft a new interface.",
                    "lane": "prototype",
                    "status": "open",
                    "acceptance_criteria": ["The new interface can be previewed."],
                }],
            },
        )
    source = service.dev_scenarios_root / "recipes" / "webui.json"
    content = source.read_bytes()
    brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "ticket_id": "dticket.validation-direct",
            "summary": "Validate the already repaired source snapshot.",
            "repair_hints": {
                "profile": "surgical_ui",
                "validation_only": True,
                "target_files": ["scenarios/recipes/webui.json"],
                "target_refs": ["file:scenarios/recipes/webui.json"],
                "acceptance_checks": ["The guarded source passes validation."],
                "source_preconditions": [
                    {
                        "path": "scenarios/recipes/webui.json",
                        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
                        "size": len(content),
                    }
                ],
                "requires_root_mcp": False,
            },
        },
        sort_keys=True,
    )

    def reject_prototype(*_args, **_kwargs):
        raise AssertionError("validation-only Dev Ticket must not request Prototype acceptance")

    monkeypatch.setattr(
        type(service._workflow()),
        "require_current_prototype_acceptance",
        reject_prototype,
    )

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=brief,
        links={
            "development_ticket_id": "dticket.validation-direct",
            "builder_repair_id": "repair.validation-direct",
        },
    )

    task = service.factory.read_task(started["session"]["current_task_id"])
    assert task["result"]["execution_strategy"] == "validation_only"
    assert task["result"]["no_source_change"] is True
    assert started["session"]["prototype_acceptance"] is None
    if pending_prototype:
        current = workflow.describe("scenario", "recipes")
        assert current["change_set"]["change_set_id"] != "CH-draft"
        assert current["change_set"]["source_message_ids"] == ["dticket.validation-direct"]
        draft = workflow.focus_change("scenario", "recipes", "CH-draft")["workflow"]
        assert draft["change_set"]["gate"] == "prototype"
        assert draft["change_set"]["issues"][0]["status"] == "open"
        assert draft["prototype"]["acceptance"] is None


def test_followup_does_not_replay_one_shot_structured_repair_constraints(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    stale_brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "ticket_id": "dticket.stale",
            "repair_hints": {
                "profile": "surgical_data",
                "target_files": ["skills/recipes_skill/skill.yaml"],
                "max_changed_files": 1,
                "structured_edits": {
                    "schema": "adaos.builder.structured_edits.v1",
                    "operations": [
                        {
                            "op": "replace_text",
                            "path": "skills/recipes_skill/skill.yaml",
                            "old": "dependencies: []",
                            "new": "dependencies: []",
                            "expected_count": 1,
                        }
                    ],
                },
            },
        }
    )
    session = service.get_session("scenario", "recipes")
    assert session is not None
    session["implementation_brief"] = stale_brief
    session["brief_path"] = "artifact://brief/stale"
    session["links"] = {"development_ticket_id": "dticket.stale"}
    service._save_session(session)

    instruction = "Replace prototype records with authoritative service-backed data."
    followed = service.submit_turn(
        text=instruction,
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
    )

    task = service.factory.read_task(followed["session"]["current_task_id"])
    request = task["realize_request"]
    assert request["source"]["text"] == instruction
    assert request["artifacts"]["implementation_brief"] == instruction
    assert request["artifacts"]["base_implementation_brief"] == stale_brief
    assert request["artifacts"]["implementation_brief_path"] is None
    assert request["artifacts"]["base_implementation_brief_path"] == (
        "artifact://brief/stale"
    )
    assert request["artifacts"]["repair_hints"] == {
        "source_preconditions": [],
        "target_files": [],
    }
    assert "structured_edits" not in request["artifacts"]["repair_hints"]
    assert "mode" not in request["constraints"]
    assert "exact_changed_paths" not in request["constraints"]
    assert task["result"]["execution_strategy"] == "codex"


def test_validation_only_followup_does_not_reuse_one_shot_context_semantics(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    source = service.dev_scenarios_root / "recipes" / "webui.json"
    content = source.read_bytes()
    brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "ticket_id": "dticket.validation-continuation",
            "summary": "Validate the prepared scenario source.",
            "repair_hints": {
                "profile": "surgical_ui",
                "validation_only": True,
                "target_files": ["scenarios/recipes/webui.json"],
                "source_preconditions": [
                    {
                        "path": "scenarios/recipes/webui.json",
                        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
                        "size": len(content),
                    }
                ],
            },
        }
    )
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=brief,
        links={"development_ticket_id": "dticket.validation-continuation"},
        execution_budget={"max_context_tokens": 40_000, "max_model_tokens": 40_000},
    )

    service.submit_turn(
        text="Resume the requalified Dev Ticket repair from its preserved candidate.",
        object_type="scenario",
        object_id="recipes",
    )

    current = service.get_session("scenario", "recipes")
    assert current is not None
    assert current["context_control"]["model_call_expected"] is True
    assert current["context_control"]["context_budget_source"] == "explicit"
    assert current["context_control"]["required_estimated_tokens"] < 40_000
    task = service.factory.read_task(str(current["current_task_id"]))
    assert task["status"] == "completed"
    result = service._contexts().get_artifact(str(task["result_ref"]))
    assert result["execution_strategy"] == "codex"


def test_validation_only_budget_projection_is_not_applicable() -> None:
    task = {
        "assigned_at": "2026-09-01T23:00:00Z",
        "updated_at": "2026-09-01T23:01:00Z",
        "realize_request": {
            "artifacts": {
                "execution_budget": {
                    "max_model_tokens": 8_000,
                    "token_budget_metric": "fresh_plus_output",
                },
                "repair_hints": {"validation_only": True},
            }
        },
    }

    projected = BuilderAutomationService._budget_usage_projection(
        status="completed",
        task=task,
        local_run={},
    )

    assert projected is not None
    assert projected["observed"]["budget_tokens"] == 0
    assert projected["status"] == "not_applicable"


@pytest.mark.parametrize(
    ("validation_failure_message", "expected_reason"),
    [
        (
            "ValueError: Codex changed paths outside the exact repair files: "
            "['skills/demo/tests/test_actual.py']",
            "repair_envelope_requalified_after_path_guard",
        ),
        (
            "ValueError: repair requires successful Root MCP evidence for "
            "adaos_task_root:an admitted tool on the admitted target",
            "trusted_root_mcp_validation_retry",
        ),
        (
            "ValueError: large declarative manifest rewrite is not admitted for "
            "this bounded Builder task: scenarios/demo/webui.json (+40/-200)",
            "manifest_scope_requalified_after_guard",
        ),
        (
            "RuntimeError: Generated project validation failed: large declarative "
            "manifest rewrite is not admitted for this bounded Builder task: "
            "scenarios/demo/webui.json (+1141/-870)",
            "manifest_scope_requalified_after_guard",
        ),
        (
            "ValueError: validation-only repair requires source preconditions "
            "for every exact path",
            "validation_scope_requalified_after_guard",
        ),
    ],
)
def test_validation_failure_reuses_original_budget_candidate_after_requalification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    validation_failure_message: str,
    expected_reason: str,
) -> None:
    service = _service(tmp_path)
    source_task_id = "task.source-budget-candidate"
    finalizer_task_id = "task.failed-path-guard"
    source_run = service.runs_root / source_task_id
    (source_run / "workspace" / ".git").mkdir(parents=True)
    (source_run / "input").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    finalizer_run = service.runs_root / finalizer_task_id
    (finalizer_run / "input").mkdir(parents=True)
    (finalizer_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_checkpoint": {
                            "mode": "validate_preserved_candidate",
                            "source_task_id": source_task_id,
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    tasks = {
        source_task_id: {
            "task_id": source_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.source-budget",
                    "message": "Codex token budget exceeded: 50001 > 45000",
                }
            ],
        },
        finalizer_task_id: {
            "task_id": finalizer_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.path-guard",
                    "message": validation_failure_message,
                }
            ],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["skills/demo/skill.yaml"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": finalizer_task_id}
    )

    assert checkpoint is not None
    assert checkpoint["mode"] == "validate_preserved_candidate"
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["failure_id"] == "failure.source-budget"
    assert checkpoint["trigger_failure_id"] == "failure.path-guard"
    assert checkpoint["reason"] == expected_reason
    assert checkpoint["continuation_contract"] == continuation_contract


def test_manifest_scope_requalification_admits_only_the_preserved_candidate(
) -> None:
    checkpoint = {
        "schema": "adaos.builder.automation_continuation_checkpoint.v1",
        "mode": "validate_preserved_candidate",
        "source_task_id": "task.source",
        "failure_id": "failure.source",
        "reason": "manifest_scope_requalified_after_guard",
        "continuation_contract": automation_module._continuation_contract(),
    }

    assert automation_module._continuation_allows_large_manifest_rewrite(checkpoint)
    assert not automation_module._continuation_allows_large_manifest_rewrite(
        {**checkpoint, "reason": "codex_token_budget_exceeded"}
    )
    assert automation_module._continuation_allows_large_manifest_rewrite(
        {
            **checkpoint,
            "reason": "deterministic_validation_failure",
            "allow_large_manifest_rewrite": True,
        }
    )
    assert not automation_module._continuation_allows_large_manifest_rewrite(
        {**checkpoint, "source_task_id": ""}
    )
    assert not automation_module._continuation_allows_large_manifest_rewrite(None)
    assert automation_module._continuation_allows_large_manifest_rewrite(
        {
            **checkpoint,
            "mode": "resume_preserved_candidate",
            "reason": "blocking_development_feedback",
            "allow_large_manifest_rewrite": True,
        }
    )
    assert not automation_module._continuation_allows_large_manifest_rewrite(
        {
            **checkpoint,
            "mode": "resume_preserved_candidate",
            "reason": "blocking_development_feedback",
            "allow_large_manifest_rewrite": False,
        }
    )


def test_manifest_guard_retries_same_candidate_before_model_without_waiver(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    task_id = "task.resume-manifest-guard"
    run_root = service.runs_root / task_id
    (run_root / "input").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    source_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "sdk_contract_digest": "sha256:source",
    }
    prior_checkpoint = {
        "schema": "adaos.builder.automation_continuation_checkpoint.v1",
        "mode": "resume_preserved_candidate",
        "source_task_id": "task.source-candidate",
        "failure_id": "failure.source-candidate",
        "trigger_failure_id": "failure.empty-retry",
        "reason": "blocking_development_feedback",
        "source_changed_paths": ["scenarios/applications/webui.json"],
        "source_continuation_contract": source_contract,
        "continuation_contract": continuation_contract,
    }
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_contract": continuation_contract,
                        "continuation_checkpoint": prior_checkpoint,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.manifest-guard",
                    "message": "ValueError: large declarative manifest rewrite is not admitted",
                }
            ],
        }
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id}
    )

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == "task.source-candidate"
    assert checkpoint["failure_id"] == "failure.source-candidate"
    assert checkpoint["trigger_failure_id"] == "failure.manifest-guard"
    assert checkpoint["guard_retry_reason"] == (
        "manifest_scope_requalified_after_guard"
    )
    assert checkpoint["allow_large_manifest_rewrite"] is False

    (run_root / "runtime").mkdir()
    (run_root / "runtime" / "codex-final.md").write_text(
        '{"status":"completed","report":"repair attempted","questions":[]}',
        encoding="utf-8",
    )
    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id}
    )
    assert checkpoint is not None
    assert checkpoint["allow_large_manifest_rewrite"] is True


@pytest.mark.parametrize("model_required", [False, True])
def test_initial_manifest_guard_failure_preserves_its_own_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model_required: bool,
) -> None:
    service = _service(tmp_path)
    task_id = "task.initial-manifest-candidate"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda current_task_id: {
            "task_id": current_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.initial-manifest",
                    **({"stage": "deterministic_validation", "details": {
                        "classification": {
                            "schema": "adaos.builder.failure_classification.v1",
                            "model_rerun_required": True,
                        },
                    }} if model_required else {}),
                    "message": (
                        "RuntimeError: Generated project validation failed: large "
                        "declarative manifest rewrite is not admitted for this "
                        "bounded Builder task"
                    ),
                }
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["skills/demo/skill.yaml"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id}
    )

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == task_id
    assert checkpoint["failure_id"] == "failure.initial-manifest"
    assert checkpoint["reason"] == (
        "deterministic_validation_failure" if model_required else "manifest_scope_requalified_after_guard"
    )
    assert checkpoint["mode"] == (
        "resume_preserved_candidate" if model_required else "validate_preserved_candidate"
    )
    assert automation_module._continuation_allows_large_manifest_rewrite(checkpoint) is not model_required


@pytest.mark.parametrize("sdk_refresh", [False, True])
def test_failed_validation_only_descendant_keeps_required_model_repair_and_source_guard(tmp_path, monkeypatch, sdk_refresh):
    service = _service(tmp_path)
    source_id, child_id = "task.source-repair", "task.validation-only"
    contract = automation_module._continuation_contract()
    source_contract = {**contract, "sdk_contract_digest": "sha256:" + "a" * 64} if sdk_refresh else contract
    source_failure = {
        "failure_id": "failure.source",
        "stage": "deterministic_validation",
        "message": "Generated project validation failed: large declarative manifest rewrite is not admitted",
        "details": {"classification": {
            "schema": "adaos.builder.failure_classification.v1",
            "candidate_checkpoint_ready": True,
            "model_rerun_required": True,
        }},
    }
    child_failure = {
        "failure_id": "failure.import",
        "stage": "workspace_preparing",
        "failure_class": "policy_failure",
        "message": "large declarative manifest rewrite is not admitted",
    }
    tasks = {
        source_id: {"status": "failed", "failure_history": [source_failure]},
        child_id: {"status": "failed", "failure_history": [child_failure]},
    }
    for task_id in tasks:
        root = service.runs_root / task_id
        (root / "workspace" / ".git").mkdir(parents=True)
        (root / "input").mkdir()
        artifacts = {"continuation_contract": source_contract}
        if task_id == child_id:
            artifacts["continuation_checkpoint"] = {
                "mode": "validate_preserved_candidate",
                "model_policy": "forbid",
                "reason": "deterministic_validation_failure",
                "source_task_id": source_id,
                "failure_id": "failure.source",
                "continuation_contract": source_contract,
            }
        (root / "input" / "assignment.json").write_text(
            json.dumps({"realize_request": {"artifacts": artifacts}}), encoding="utf-8")
    service.factory = SimpleNamespace(read_task=tasks.__getitem__)
    monkeypatch.setattr(automation_module, "_preserved_candidate_has_changes",
                        lambda root: root.name == source_id)
    monkeypatch.setattr(automation_module, "_preserved_candidate_changed_paths",
                        lambda root: ["scenarios/recipes/scenario.json"] if root.name == source_id else [])
    checkpoint = service._budget_continuation_checkpoint({
        "current_task_id": child_id, "task_history": [source_id, child_id],
    })
    assert checkpoint["source_task_id"] == source_id
    assert checkpoint["trigger_failure_id"] == "failure.import"
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_continuation_contract"] == source_contract
    assert checkpoint["continuation_contract"] == contract
    assert checkpoint.get("model_policy") != "forbid"
    assert not automation_module._continuation_allows_large_manifest_rewrite(checkpoint)
    assert automation_module._retained_retry_brief({
        "last_execution_brief": automation_module._PRESERVED_VALIDATION_INSTRUCTION,
        "implementation_brief": "Keep the approved application requirements.",
    }, checkpoint) == "Keep the approved application requirements."


def test_structured_manifest_conflict_skips_the_extra_model_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    task_id = "task.structured-manifest-conflict"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    (run_root / "output").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    report = (
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"conflicting_contract","summary":"Required realization '
        'conflicts with the bounded declarative rewrite restriction.",'
        '"blocking":true,"details":"The scaffold manifest needs a large rewrite.",'
        '"evidence_refs":[{"type":"file",'
        '"ref":"scenarios/demo/webui.json"}]}]}\n```'
    )
    (run_root / "output" / "last_message.md").write_text(
        json.dumps({"status": "blocked", "report": report, "questions": []}),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.structured-manifest",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["scenarios/demo/webui.json"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id}
    )

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == task_id
    assert checkpoint["reason"] == "manifest_scope_requalified_after_guard"
    assert automation_module._continuation_allows_large_manifest_rewrite(checkpoint)


def test_manifest_candidate_survives_a_worker_boundary_compatibility_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    source_task_id = "task.manifest-source"
    retry_task_id = "task.manifest-retry"
    continuation_contract = automation_module._continuation_contract()
    for task_id in (source_task_id, retry_task_id):
        (service.runs_root / task_id / "workspace" / ".git").mkdir(parents=True)
        (service.runs_root / task_id / "input").mkdir(parents=True)
    (service.runs_root / source_task_id / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    source_checkpoint = {
        "mode": "validate_preserved_candidate",
        "source_task_id": source_task_id,
        "reason": "manifest_scope_requalified_after_guard",
        "continuation_contract": continuation_contract,
    }
    (service.runs_root / retry_task_id / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_contract": continuation_contract,
                        "continuation_checkpoint": source_checkpoint,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    tasks = {
        source_task_id: {
            "task_id": source_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.manifest-source",
                    "message": (
                        "Generated project validation failed: large declarative "
                        "manifest rewrite is not admitted"
                    ),
                }
            ],
        },
        retry_task_id: {
            "task_id": retry_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.compatibility",
                    "message": (
                        "continuation source task did not stop at an eligible "
                        "preservation boundary"
                    ),
                }
            ],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["scenarios/demo/webui.json"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {
            "current_task_id": retry_task_id,
            "task_history": [source_task_id, retry_task_id],
        }
    )

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["trigger_failure_id"] == "failure.compatibility"
    assert checkpoint["reason"] == "manifest_scope_requalified_after_guard"


def test_mcp_retry_preserves_underlying_validation_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    source_task_id = "task.validation-source"
    retry_task_id = "task.mcp-retry"
    source_run = service.runs_root / source_task_id
    (source_run / "workspace" / ".git").mkdir(parents=True)
    (source_run / "input").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    retry_run = service.runs_root / retry_task_id
    (retry_run / "input").mkdir(parents=True)
    (retry_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_checkpoint": {
                            "mode": "validate_preserved_candidate",
                            "source_task_id": source_task_id,
                            "reason": "deterministic_validation_failure",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    tasks = {
        source_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.validation",
                    "message": "Generated project validation failed: data_routes.budget_missing",
                }
            ],
        },
        retry_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.mcp",
                    "message": "task-scoped Root MCP validation call failed",
                }
            ],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["skills/demo/skill.yaml"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": retry_task_id}
    )

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["failure_id"] == "failure.validation"
    assert checkpoint["trigger_failure_id"] == "failure.mcp"
    assert checkpoint["reason"] == "deterministic_validation_failure"


def test_identity_retry_preserves_underlying_validation_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    source_task_id = "task.validation-source"
    retry_task_id = "task.identity-retry"
    source_run = service.runs_root / source_task_id
    (source_run / "workspace" / ".git").mkdir(parents=True)
    (source_run / "input").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    retry_run = service.runs_root / retry_task_id
    (retry_run / "input").mkdir(parents=True)
    (retry_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_checkpoint": {
                            "mode": "validate_preserved_candidate",
                            "source_task_id": source_task_id,
                            "reason": "deterministic_validation_failure",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    tasks = {
        source_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.validation",
                    "message": "Generated project validation failed: data_routes.budget_missing",
                }
            ],
        },
        retry_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.identity",
                    "message": (
                        "accepted Prototype canonical webui.json does not match "
                        "its acceptance digest"
                    ),
                }
            ],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["skills/demo/skill.yaml"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": retry_task_id}
    )

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["failure_id"] == "failure.validation"
    assert checkpoint["trigger_failure_id"] == "failure.identity"
    assert checkpoint["reason"] == "deterministic_validation_failure"


def test_identity_retry_for_fresh_followup_does_not_restore_older_candidate(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    current_task_id = "task.followup-without-receipt"
    prior_task_id = "task.old-continuation"
    current_input = service.runs_root / current_task_id / "input"
    current_input.mkdir(parents=True)
    (current_input / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "source": {"type": "builder_automation_chat"},
                    "artifacts": {},
                }
            }
        ),
        encoding="utf-8",
    )
    prior_input = service.runs_root / prior_task_id / "input"
    prior_input.mkdir(parents=True)
    (prior_input / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_checkpoint": {
                            "mode": "validate_preserved_candidate",
                            "source_task_id": "task.stale-candidate",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    tasks = {
        current_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "message": (
                        "accepted Prototype canonical webui.json does not match "
                        "its acceptance digest"
                    )
                }
            ],
        }
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])

    checkpoint = service._budget_continuation_checkpoint(
        {
            "current_task_id": current_task_id,
            "task_history": [prior_task_id, current_task_id],
        }
    )

    assert checkpoint is None


def test_followup_retains_trusted_prototype_identity(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    task_id = "task.accepted-prototype"
    identity = {
        "schema": "adaos.builder.accepted_prototype_identity.v1",
        "revision": "036",
        "canonical_path": "scenarios/web_desktop/webui.json",
        "canonical_digest_algorithm": "prototype_webui_digest.v1",
        "expected_canonical_digest": "sha256:accepted",
        "actual_canonical_digest": "sha256:accepted",
        "raw_sha256": "sha256:raw",
        "matches_acceptance": True,
        "verification_owner": "trusted_worker",
    }
    path = service.runs_root / task_id / "input"
    path.mkdir(parents=True)
    (path / "accepted-prototype-identity.json").write_text(
        json.dumps(identity),
        encoding="utf-8",
    )

    retained = service._retained_accepted_prototype_identity(
        {
            "current_task_id": "task.current",
            "task_history": [task_id],
            "prototype_acceptance": {
                "revision": "036",
                "webui_digest": "sha256:accepted",
            },
        }
    )

    assert retained == identity


def test_followup_refreshes_cbs_for_current_prototype_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.services.applications.cbs import ApplicationCBSService
    from adaos.services.builder import cbs as builder_cbs

    service = _service(tmp_path)
    acceptance = {
        "schema": "adaos.builder.prototype_acceptance.v1",
        "digest": "sha256:current-acceptance",
    }
    compiled = {
        "application_ref": "scenario:web_desktop",
        "compilation_digest": "sha256:current-compilation",
        "source_acceptance_digest": "sha256:current-acceptance",
    }
    registered = {**compiled, "registered": True}
    observed: dict[str, object] = {}

    def compile_acceptance(value):
        observed["acceptance"] = dict(value)
        return compiled

    monkeypatch.setattr(builder_cbs, "compile_prototype_cbs", compile_acceptance)
    monkeypatch.setattr(
        ApplicationCBSService,
        "inspect",
        lambda self, application_ref: {
            "application_ref": application_ref,
            "compilation_digest": "sha256:stale-compilation",
        },
    )

    def register(self, value, *, expected_previous_digest=None):
        observed["registered"] = dict(value)
        observed["expected_previous_digest"] = expected_previous_digest
        return registered

    monkeypatch.setattr(ApplicationCBSService, "register", register)
    session = {
        "object_type": "scenario",
        "cbs_compilation": {
            "compilation_digest": "sha256:stale-compilation",
        },
    }

    service._refresh_followup_cbs_compilation(
        session,
        prototype={"acceptance": acceptance},
    )

    assert observed["acceptance"] == acceptance
    assert observed["registered"] == compiled
    assert observed["expected_previous_digest"] == "sha256:stale-compilation"
    assert session["cbs_compilation"] == registered
    assert session["prototype_acceptance"] == acceptance


def test_submit_refreshes_prototype_acceptance_before_continuation_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    current_acceptance = {
        "schema": "adaos.builder.prototype_acceptance.v1",
        "digest": "sha256:accepted-v2",
        "revision": "009",
    }
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "failed",
            "iteration": 1,
            "change_set_id": "change.recipes",
            "current_task_id": "task.old-acceptance",
            "prototype_acceptance": {"digest": "sha256:accepted-v1"},
            "updated_at": "2026-11-04T00:00:00+00:00",
        }
    )
    transitions: list[str] = []
    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "prototype",
            "governed": {"state": "automation_ready"},
            "prototype": {
                "acceptance": current_acceptance,
                "acceptance_required": False,
            },
            "change_set": {
                "change_set_id": "change.recipes",
                "status": "approved",
                "gate": "automation",
            },
        },
        transition=lambda *_args, **_kwargs: transitions.append(_args[2]) or {},
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    observed: dict[str, object] = {}

    def qualify(_self, session):
        observed["prototype_acceptance"] = dict(
            session.get("prototype_acceptance") or {}
        )
        return None

    monkeypatch.setattr(
        BuilderAutomationService, "_qualified_continuation_checkpoint", qualify
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_refresh_followup_cbs_compilation",
        lambda self, session, *, prototype: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_refresh_session_companion_skill_ids",
        lambda self, session: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_capture_preview_binding", lambda self, session: None
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda self, session, **_kwargs: {"task": {"task_id": "task.current"}},
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_notify_started_session", lambda self, session: session
    )
    monkeypatch.setattr(BuilderAutomationService, "_launch_worker", lambda *_args: None)

    result = service.submit_turn(
        text="Implement the newly accepted Prototype.",
        object_type="scenario",
        object_id="recipes",
    )

    assert result["status"] == "automation_queued"
    assert observed["prototype_acceptance"] == current_acceptance
    assert transitions == ["automation_started"]


def test_new_automation_after_trial_rejection_retains_snapshot_prototype_identity(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    task_id = "task.completed-automation"
    identity = {
        "schema": "adaos.builder.accepted_prototype_identity.v1",
        "revision": "036",
        "canonical_path": "scenarios/web_desktop/webui.json",
        "canonical_digest_algorithm": "prototype_webui_digest.v1",
        "expected_canonical_digest": "sha256:accepted",
        "actual_canonical_digest": "sha256:accepted",
        "raw_sha256": "sha256:raw",
        "matches_acceptance": True,
        "verification_owner": "trusted_worker",
    }
    identity_path = service.runs_root / task_id / "input"
    identity_path.mkdir(parents=True)
    (identity_path / "accepted-prototype-identity.json").write_text(
        json.dumps(identity), encoding="utf-8"
    )
    snapshot_path = (
        service.state_dir
        / "builder"
        / "workflow_snapshots"
        / "scenario"
        / "web_desktop"
        / "automation"
    )
    snapshot_path.mkdir(parents=True)
    (snapshot_path / "snapshot.json").write_text(
        json.dumps(
            {
                "schema": "adaos.builder.automation_snapshot.v2",
                "object_type": "scenario",
                "object_id": "web_desktop",
                "task_id": task_id,
            }
        ),
        encoding="utf-8",
    )

    retained = service._retained_accepted_prototype_identity(
        {
            "object_type": "scenario",
            "object_id": "web_desktop",
            "current_task_id": "task.new-failed-start",
            "task_history": ["task.new-failed-start"],
            "prototype_acceptance": {
                "revision": "036",
                "webui_digest": "sha256:accepted",
            },
        }
    )

    assert retained == identity


def test_structured_mcp_retry_recovers_checkpoint_from_task_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    source_task_id = "task.validation-source"
    prior_retry_id = "task.prior-retry"
    current_task_id = "task.structured-retry"
    continuation_contract = automation_module._continuation_contract()
    source_run = service.runs_root / source_task_id
    (source_run / "workspace" / ".git").mkdir(parents=True)
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    prior_run = service.runs_root / prior_retry_id
    (prior_run / "input").mkdir(parents=True)
    (prior_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_checkpoint": {
                            "mode": "validate_preserved_candidate",
                            "source_task_id": source_task_id,
                            "reason": "deterministic_validation_failure",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    current_run = service.runs_root / current_task_id
    (current_run / "input").mkdir(parents=True)
    (current_run / "input" / "assignment.json").write_text("{}", encoding="utf-8")
    tasks = {
        source_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.validation",
                    "message": "Generated project validation failed: data_routes.budget_missing",
                }
            ],
        },
        current_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.structured",
                    "message": (
                        "structured edits cannot satisfy a required Root MCP check "
                        "without trusted evidence"
                    ),
                }
            ],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["skills/demo/skill.yaml"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {
            "current_task_id": current_task_id,
            "task_history": [source_task_id, prior_retry_id, current_task_id],
        }
    )

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["trigger_failure_id"] == "failure.structured"
    assert checkpoint["reason"] == "deterministic_validation_failure"


@pytest.mark.parametrize(
    "reason", ["deterministic_validation_failure", "development_feedback_requalified"]
)
def test_project_validation_failure_preserves_candidate_for_structured_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    service = _service(tmp_path)
    task_id = "task.validation-candidate"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    if reason == "development_feedback_requalified":
        (run_root / "runtime").mkdir()
        (run_root / "runtime" / "codex-final.md").write_text(
            '```adaos-development-feedback\n{"schema":"adaos.development_feedback_output.v1",'
            '"items":[{"category":"validation_gap","summary":"Browser not checked",'
            '"blocking":false,"target_refs":["adaos.sdk.access.require"]}]}\n```',
            encoding="utf-8",
        )
    continuation_contract = automation_module._continuation_contract()
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.validation",
                    "stage": "development_feedback"
                    if reason == "development_feedback_requalified"
                    else "deterministic_validation",
                    "message": (
                        "ValueError: development feedback target_refs are invalid"
                        if reason == "development_feedback_requalified"
                        else "RuntimeError: Generated project validation failed: "
                        "skills/demo/skill.yaml: data_routes.budget_missing"
                    ),
                    "details": {
                        "classification": {
                            "schema": "adaos.builder.failure_classification.v1",
                            "model_rerun_required": True,
                        }
                    },
                }
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["skills/demo/skill.yaml"],
    )

    checkpoint = service._budget_continuation_checkpoint({"current_task_id": task_id})

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == task_id
    assert checkpoint["failure_id"] == "failure.validation"
    assert checkpoint["reason"] == reason
    assert checkpoint["mode"] == "resume_preserved_candidate"


@pytest.mark.parametrize(("stage", "failure_class", "failure_message"), [
    ("model_execution", "platform_failure", "RuntimeError: Codex exited with code 1: websocket 403"),
    ("model_execution", "external_failure", "ValueError: repair requires successful Root MCP evidence for task_root on hub:sn_demo"),
    ("root_mcp_validation", "external_failure", "ValueError: task-scoped Root MCP validation call failed for get_managed_target"),
])
def test_completed_terminal_outcome_revalidates_without_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    failure_class: str,
    failure_message: str,
) -> None:
    service = _service(tmp_path)
    task_id = "task.transport-terminal"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    (run_root / "output").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    (run_root / "output" / "codex-live.jsonl").write_text(
        '{"type":"turn.completed"}\n', encoding="utf-8"
    )
    (run_root / "output" / "last_message.md").write_text(
        json.dumps(
            {
                "status": "completed",
                "report": "Candidate is ready for independent validation.",
                "questions": [],
            }
        ),
        encoding="utf-8",
    )
    failure = {
        "failure_id": "failure.transport",
        "stage": stage,
        "failure_class": failure_class,
        "message": failure_message,
        "details": {
            "classification": {
                "schema": "adaos.builder.failure_classification.v1",
                "model_rerun_required": True,
            }
        },
    }
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [failure],
        }
    )
    monkeypatch.setattr(
        type(service),
        "_request_matches_current_prototype_acceptance",
        lambda _self, *_args: True,
    )
    monkeypatch.setattr(
        automation_module, "_preserved_candidate_has_changes", lambda _root: True
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _root: ["skills/demo/skill.yaml"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id}
    )

    assert checkpoint is not None
    assert checkpoint["mode"] == "validate_preserved_candidate"
    assert checkpoint["reason"] == "terminal_outcome_recovered"
    assert checkpoint["source_task_id"] == task_id


@pytest.mark.parametrize("committed,commit_hash,changed_paths,expected", [
    (True, "a" * 40, ["skills/demo/engine.py"], None),
    (True, "a" * 40, ["skills/demo/other.py"], "task.partial"),
    (True, "", ["skills/demo/engine.py"], "task.partial"),
    (True, "a" * 40, [], "task.partial"),
    (False, "a" * 40, ["skills/demo/engine.py"], "task.partial"),
])
def test_committed_descendant_supersedes_only_covered_dirty_candidate_paths(
    tmp_path, monkeypatch, committed, commit_hash, changed_paths, expected,
):
    service = _service(tmp_path)
    tasks = {
        "task.partial": {"status": "failed", "failure_history": [{"stage": "development_feedback"}]},
        "task.newer": {"status": "completed" if committed else "failed",
            "result": {"commit_hash": commit_hash, "changed_paths": changed_paths}},
    }
    service.factory = SimpleNamespace(read_task=tasks.__getitem__)
    monkeypatch.setattr(automation_module, "preservable_blocking_feedback_message",
        lambda root, failure: "blocked" if root.name == "task.partial" else None)
    monkeypatch.setattr(automation_module, "_preserved_candidate_has_changes", lambda root: True)
    monkeypatch.setattr(automation_module, "_preserved_candidate_changed_paths",
        lambda root: ["skills/demo/engine.py"])
    found = service._latest_blocking_candidate_source(
        {"task_history": ["task.partial", "task.newer", "task.retry"]}, exclude_task_id="task.retry")
    assert (found[0] if found else None) == expected


def test_latest_candidate_includes_retained_deterministic_validation_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    task_id = "task.retained-validation"
    failure = {
        "stage": "deterministic_validation",
        "message": "Generated project validation failed: one focused check",
    }
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "status": "failed",
            "failure_history": [failure],
        }
    )
    monkeypatch.setattr(
        automation_module, "preservable_blocking_feedback_message", lambda *_: None
    )
    monkeypatch.setattr(
        automation_module, "_interrupted_model_candidate_failure", lambda *_: False
    )
    monkeypatch.setattr(
        automation_module, "_retained_validation_boundary", lambda *_: True
    )
    monkeypatch.setattr(
        automation_module, "_preserved_candidate_has_changes", lambda *_: True
    )

    found = service._latest_blocking_candidate_source(
        {"task_history": [task_id, "task.retry"]},
        exclude_task_id="task.retry",
    )

    assert found is not None
    assert found[0] == task_id


def test_blocking_feedback_resumes_latest_edited_candidate_after_empty_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    candidate_task_id = "task.blocked-candidate"
    empty_retry_task_id = "task.empty-retry"
    source_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "sdk_contract_digest": "sha256:old",
    }
    tasks = {}
    for task_id in (candidate_task_id, empty_retry_task_id):
        run_root = service.runs_root / task_id
        (run_root / "workspace" / ".git").mkdir(parents=True)
        (run_root / "input").mkdir(parents=True)
        (run_root / "runtime").mkdir(parents=True)
        (run_root / "input" / "assignment.json").write_text(
            json.dumps(
                {
                    "realize_request": {
                        "links": {
                            "prototype_acceptance_digest": "sha256:accepted-v1"
                        },
                        "artifacts": {"continuation_contract": source_contract}
                    }
                }
            ),
            encoding="utf-8",
        )
        (run_root / "runtime" / "codex-final.md").write_text(
            '```adaos-development-feedback\n'
            '{"schema":"adaos.development_feedback_output.v1","items":['
            '{"category":"insufficient_context","summary":"Use retained candidate",'
            '"blocking":true,"target_refs":["scenario:applications"]}]}\n```',
            encoding="utf-8",
        )
        tasks[task_id] = {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": f"failure.{task_id}",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda run_root: run_root.name == candidate_task_id,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda run_root: (
            ["scenarios/applications/webui.json"]
            if run_root.name == candidate_task_id
            else []
        ),
    )

    session = {
        "current_task_id": empty_retry_task_id,
        "task_history": [candidate_task_id, empty_retry_task_id],
        "prototype_acceptance": {"digest": "sha256:accepted-v1"},
    }
    checkpoint = service._budget_continuation_checkpoint(session)

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["reason"] == "blocking_development_feedback"
    assert checkpoint["source_task_id"] == candidate_task_id
    assert checkpoint["trigger_failure_id"] == f"failure.{empty_retry_task_id}"
    assert checkpoint["source_continuation_contract"] == source_contract
    assert checkpoint["continuation_contract"] == (
        automation_module._continuation_contract()
    )
    assert checkpoint["source_changed_paths"] == [
        "scenarios/applications/webui.json"
    ]

    tasks[empty_retry_task_id]["failure_history"][-1] = {
        "failure_id": "failure.transient-model",
        "stage": "model_execution",
        "message": "RuntimeError: Codex exited with code 4294967295",
    }
    checkpoint = service._budget_continuation_checkpoint(session)
    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == candidate_task_id
    assert checkpoint["trigger_failure_id"] == "failure.transient-model"

    tasks[empty_retry_task_id]["failure_history"][-1] = {
        "failure_id": "failure.source-refresh", "stage": "workspace_preparing",
        "message": "ValueError: continuation candidate source snapshot is stale",
    }
    checkpoint = service._budget_continuation_checkpoint(session)
    assert checkpoint and checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == candidate_task_id
    assert checkpoint["trigger_failure_id"] == "failure.source-refresh"

    session["prototype_acceptance"] = {"digest": "sha256:accepted-v2"}
    assert service._budget_continuation_checkpoint(session) is None


def test_blocking_feedback_resumes_clean_materialized_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    task_id = "task.materialized-feedback"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    (run_root / "runtime").mkdir(parents=True)
    source_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "sdk_contract_digest": "sha256:source",
    }
    snapshot_digest = "sha256:" + "a" * 64
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "scenario", "id": "applications"},
                "forge": {"source_snapshot": {"digest": snapshot_digest}},
                "realize_request": {
                    "artifacts": {"continuation_contract": source_contract}
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "runtime" / "codex-final.md").write_text(
        '```adaos-development-feedback\n'
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"insufficient_context","summary":"Use runtime scope",'
        '"blocking":true,"target_refs":["scenario:applications"]}]}\n```',
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.materialized",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: False,
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id, "task_history": [task_id]}
    )

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_materialized_candidate"
    assert checkpoint["source_task_id"] == task_id
    assert checkpoint["source_snapshot_digest"] == snapshot_digest
    assert checkpoint["source_changed_paths"] == []
    assert checkpoint["source_continuation_contract"] == source_contract


def test_clean_feedback_checkpoint_cannot_cross_prototype_acceptance(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    run_root = service.runs_root / "task.clean-feedback"
    (run_root / "input").mkdir(parents=True)
    (run_root / "input" / "assignment.json").write_text(json.dumps({
        "target": {"type": "scenario", "id": "applications"},
        "forge": {"source_snapshot": {"digest": "sha256:" + "a" * 64}},
        "realize_request": {"artifacts": {
            "continuation_contract": automation_module._continuation_contract(),
            "prototype_acceptance": {"digest": "sha256:accepted-v1"},
        }},
    }), encoding="utf-8")
    def qualify(accepted: str):
        return service._materialized_feedback_checkpoint(
            session={"prototype_acceptance": {"digest": accepted}},
            run_root=run_root, source_task_id="task.clean-feedback",
            source_failure={"failure_id": "failure.clean"}, trigger_failure_id=None,
        )
    assert qualify("sha256:accepted-v1")["mode"] == "resume_materialized_candidate"
    assert qualify("sha256:accepted-v2") is None


@pytest.mark.parametrize(
    ("materialized_content", "expected_materialized"),
    [(None, False), ("base implementation", False), ("retained implementation", True)],
)
def test_clean_feedback_checkpoint_requires_exact_dirty_ancestor_content(
    tmp_path,
    monkeypatch,
    materialized_content,
    expected_materialized,
):
    service = _service(tmp_path)
    clean = service.runs_root / "task.clean"
    dirty = service.runs_root / "task.dirty"
    artifacts = {
        "continuation_contract": automation_module._continuation_contract(),
        "prototype_acceptance": {"digest": "sha256:accepted-v1"},
    }
    for root in (clean, dirty):
        (root / "input").mkdir(parents=True)
        (root / "input" / "assignment.json").write_text(json.dumps({
            "target": {"type": "scenario", "id": "applications"},
            "forge": {"source_snapshot": {"digest": "sha256:" + "a" * 64}},
            "realize_request": {"artifacts": {**artifacts, "continuation_checkpoint": {
                "mode": "resume_materialized_candidate", "source_task_id": "task.ancestor"}}},
        }), encoding="utf-8")
    path = "skills/demo/engine.py"
    source = dirty / "workspace" / path
    source.parent.mkdir(parents=True)
    source.write_text("retained implementation")
    if materialized_content is not None:
        target = clean / "workspace" / path
        target.parent.mkdir(parents=True)
        target.write_text(materialized_content)
    monkeypatch.setattr(type(service), "_latest_blocking_candidate_source", lambda *args, **kwargs: ("task.dirty", {}, dirty))
    monkeypatch.setattr(automation_module, "_preserved_candidate_changed_paths", lambda _: [path])
    checkpoint = service._materialized_feedback_checkpoint(
        session={"prototype_acceptance": {"digest": "sha256:accepted-v1"}},
        run_root=clean, source_task_id="task.clean", source_failure={}, trigger_failure_id=None)
    if expected_materialized:
        assert checkpoint["mode"] == "resume_materialized_candidate"
    else:
        assert checkpoint is None


def test_clean_feedback_recovers_latest_interrupted_dirty_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    interrupted_id = "task.interrupted-candidate"
    clean_feedback_id = "task.clean-feedback"
    source_contract = automation_module._continuation_contract()
    acceptance = {"digest": "sha256:accepted-v1"}
    path = "skills/demo/engine.py"

    interrupted_run = service.runs_root / interrupted_id
    clean_run = service.runs_root / clean_feedback_id
    for run_root in (interrupted_run, clean_run):
        (run_root / "workspace" / ".git").mkdir(parents=True)
        (run_root / "input").mkdir(parents=True)
    candidate = interrupted_run / "workspace" / path
    candidate.parent.mkdir(parents=True)
    candidate.write_text("retained implementation", encoding="utf-8")
    materialized = clean_run / "workspace" / path
    materialized.parent.mkdir(parents=True)
    materialized.write_text("base implementation", encoding="utf-8")

    interrupted_assignment = {
        "target": {"type": "scenario", "id": "demo"},
        "realize_request": {
            "links": {"automation_session_id": "automation.scenario.demo"},
            "artifacts": {
                "continuation_contract": source_contract,
                "prototype_acceptance": acceptance,
            },
        },
    }
    clean_assignment = {
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"source_snapshot": {"digest": "sha256:" + "a" * 64}},
        "realize_request": {
            "links": {"automation_session_id": "automation.scenario.demo"},
            "artifacts": {
                "continuation_contract": source_contract,
                "prototype_acceptance": acceptance,
                "continuation_checkpoint": {
                    "mode": "resume_materialized_candidate",
                    "source_task_id": "task.lost-ancestor",
                },
            },
        },
    }
    (interrupted_run / "input" / "assignment.json").write_text(
        json.dumps(interrupted_assignment), encoding="utf-8"
    )
    (clean_run / "input" / "assignment.json").write_text(
        json.dumps(clean_assignment), encoding="utf-8"
    )
    (clean_run / "runtime").mkdir(parents=True)
    (clean_run / "runtime" / "codex-final.md").write_text(
        '```adaos-development-feedback\n'
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"missing_capability","summary":"host unavailable",'
        '"blocking":true,"target_refs":["scenario:demo"]}]}\n```',
        encoding="utf-8",
    )
    interrupted_failure = {
        "failure_id": "failure.interrupted",
        "stage": "model_execution",
        "failure_class": "platform_failure",
        "message": "Worker supervisor stopped before Codex turn completed",
        "details": {
            "classification": {
                "schema": "adaos.builder.failure_classification.v1",
                "failure_class": "platform_failure",
                "model_rerun_required": True,
                "recovery_mode": "resume_preserved_candidate",
            }
        },
    }
    clean_failure = {
        "failure_id": "failure.clean-feedback",
        "stage": "development_feedback",
        "message": "Automation blocked by reported development feedback",
    }
    tasks = {
        interrupted_id: {
            "task_id": interrupted_id,
            "status": "failed",
            "failure_history": [interrupted_failure],
        },
        clean_feedback_id: {
            "task_id": clean_feedback_id,
            "status": "failed",
            "failure_history": [clean_failure],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda run_root: run_root.name == interrupted_id,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda run_root: [path] if run_root.name == interrupted_id else [],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {
            "session_id": "automation.scenario.demo",
            "current_task_id": clean_feedback_id,
            "task_history": [interrupted_id, clean_feedback_id],
            "prototype_acceptance": acceptance,
        }
    )

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == interrupted_id
    assert checkpoint["reason"] == "interrupted_model_execution"
    assert checkpoint["trigger_failure_id"] == "failure.clean-feedback"
    assert checkpoint["source_changed_paths"] == [path]


@pytest.mark.parametrize("prototype_overlay", [False, True])
def test_preserved_candidate_preflight_selects_older_handoff_and_reports_all_checks(
    tmp_path: Path,
    prototype_overlay: bool,
) -> None:
    service = _service(tmp_path)
    candidate_task_id = "task.iteration-12"
    empty_retry_task_id = "task.iteration-14"
    run_root = service.runs_root / candidate_task_id
    workspace = run_root / "workspace"
    source = service.dev_scenarios_root / "recipes"
    shutil.copytree(source, workspace / "scenarios" / "recipes")
    LocalSkillFactoryWorker(
        state_dir=service.state_dir,
        repo_root=service.repo_root,
        dev_skills_root=service.dev_skills_root,
        dev_scenarios_root=service.dev_scenarios_root,
        runs_root=service.runs_root,
    )._init_git_workspace(workspace, "realize/iteration-12")
    candidate_file = workspace / "scenarios" / "recipes" / "webui.json"
    candidate_file.write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"candidate": True}}),
        encoding="utf-8",
    )
    current_publication = Path(service.workspace_service.scenarios_root) / "recipes"
    shutil.copytree(source, current_publication)
    snapshot_source = source
    activation_digests = None
    if prototype_overlay:
        snapshot_source = tmp_path / "accepted-prototype"
        shutil.copytree(source, snapshot_source)
        (snapshot_source / "webui.json").write_text(
            json.dumps({"schema": "adaos.webui.v1", "ui": {"prototype": True}}),
            encoding="utf-8",
        )
        activation_digests = {"scenarios/recipes": automation_module.source_tree_digest(
            source, excluded_dirs=frozenset({"artifacts"}))}
    snapshot = automation_module.capture_source_snapshot(
        state_dir=service.state_dir,
        artifacts=[("scenario", "recipes", snapshot_source)],
        activation_source_digests=activation_digests,
        attachments=[
            (
                "current_publication",
                current_publication,
                "scenarios/recipes/.builder_current_publication",
            )
        ],
        created_at="2026-09-23T00:00:00+00:00",
    )
    (run_root / "input").mkdir(parents=True)
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "task_id": candidate_task_id,
                "target": {"type": "scenario", "id": "recipes"},
                "forge": {"source_snapshot": snapshot},
                "realize_request": {
                    "artifacts": {
                        "continuation_contract": automation_module._continuation_contract()
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "output").mkdir()
    report = (
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"insufficient_context","summary":"ABI input is unavailable",'
        '"blocking":true,"target_refs":["scenario:recipes"]}]}\n```'
    )
    (run_root / "output" / "last_message.md").write_text(
        json.dumps({"status": "blocked", "report": report, "questions": []}),
        encoding="utf-8",
    )
    tasks = {
        candidate_task_id: {
            "task_id": candidate_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.iteration-12",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        },
        empty_retry_task_id: {
            "task_id": empty_retry_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.iteration-14",
                    "stage": "model_execution",
                    "message": "Codex exited before producing a candidate",
                }
            ],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": empty_retry_task_id,
        "task_history": [candidate_task_id, empty_retry_task_id],
    }

    admission = service._preserved_candidate_admission(session)

    assert admission["eligible"] is True, admission
    assert admission["source_task_id"] == candidate_task_id
    assert admission["blockers"] == []
    assert admission["checkpoint"]["mode"] == "validate_preserved_candidate"
    assert admission["checkpoint"]["model_policy"] == "forbid"
    assert admission["checkpoint"]["candidate_digest"].startswith("sha256:")
    assert all(check["status"] == "passed" for check in admission["checks"])

    retry_root = service.runs_root / empty_retry_task_id
    (retry_root / "input").mkdir(parents=True)
    (retry_root / "runtime").mkdir()
    failure = {
        "task_id": empty_retry_task_id, "stage": "workspace_preparing", "failure_class": "policy_failure",
        "message": "ValueError: large declarative manifest rewrite is not admitted for this bounded Builder task: "
                   "scenarios/recipes/webui.json (+2000/-1000)",
    }
    session.update(status="failed", last_failure=failure)
    (retry_root / "runtime" / "state.json").write_text(json.dumps({
        "status": "failed", "stage": failure["stage"], "error": failure["message"],
        "classification": {"failure_class": failure["failure_class"]},
    }), encoding="utf-8")
    retry_input = retry_root / "input" / "assignment.json"
    attempted = dict(admission["checkpoint"])
    assignment = {"realize_request": {"artifacts": {"continuation_checkpoint": attempted}}}
    retry_input.write_text(json.dumps(assignment), encoding="utf-8")
    restored = service._preserved_candidate_admission(session, source_task_id=candidate_task_id)
    assert restored["manifest_scope_review_available"] is True
    assert "allow_large_manifest_rewrite" not in restored["checkpoint"]
    later_task = "task.later-retry"
    session.update(current_task_id=later_task, last_failure={"task_id": later_task})
    session["task_history"].append(later_task)
    assert service._preserved_candidate_admission(session, source_task_id=candidate_task_id)["manifest_scope_review_available"] is True
    attempted["candidate_digest"] = "sha256:different"
    retry_input.write_text(json.dumps(assignment), encoding="utf-8")
    assert service._preserved_candidate_admission(session, source_task_id=candidate_task_id)["manifest_scope_review_available"] is False

    (source / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"new_base": True}}),
        encoding="utf-8",
    )
    stale = service._preserved_candidate_admission(
        session,
        source_task_id=candidate_task_id,
    )

    assert stale["eligible"] is False
    assert stale["checkpoint"] is None
    assert "source_artifact:scenario:recipes" in {
        blocker["code"] for blocker in stale["blockers"]
    }


def test_preserved_candidate_preflight_keeps_durable_lineage_after_package_replan(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    candidate_task_id = "task.before-package-replan"
    run_root = service.runs_root / candidate_task_id
    workspace = run_root / "workspace"
    source = service.dev_scenarios_root / "recipes"
    shutil.copytree(source, workspace / "scenarios" / "recipes")
    LocalSkillFactoryWorker(
        state_dir=service.state_dir,
        repo_root=service.repo_root,
        dev_skills_root=service.dev_skills_root,
        dev_scenarios_root=service.dev_scenarios_root,
        runs_root=service.runs_root,
    )._init_git_workspace(workspace, "realize/before-package-replan")
    (workspace / "scenarios" / "recipes" / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"candidate": True}}),
        encoding="utf-8",
    )
    snapshot = automation_module.capture_source_snapshot(
        state_dir=service.state_dir,
        artifacts=[("scenario", "recipes", source)],
        attachments=[],
        created_at="2026-09-23T00:00:00+00:00",
    )
    (run_root / "input").mkdir(parents=True)
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "task_id": candidate_task_id,
                "target": {"type": "scenario", "id": "recipes"},
                "forge": {"source_snapshot": snapshot},
                "realize_request": {
                    "links": {
                        "automation_session_id": "automation.scenario.recipes"
                    },
                    "artifacts": {
                        "continuation_contract": automation_module._continuation_contract()
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (run_root / "output").mkdir()
    report = (
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"conflicting_contract","summary":"Repair envelope is stale",'
        '"blocking":true,"target_refs":["scenario:recipes"]}]}\n```'
    )
    (run_root / "output" / "last_message.md").write_text(
        json.dumps({"status": "blocked", "report": report, "questions": []}),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.before-package-replan",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        }
    )
    session = {
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "task_history": ["task.after-package-replan"],
    }

    admission = service._preserved_candidate_admission(
        session,
        source_task_id=candidate_task_id,
    )

    assert admission["eligible"] is True, admission
    lineage = next(
        check for check in admission["checks"] if check["id"] == "source_task_lineage"
    )
    assert lineage == {
        "id": "source_task_lineage",
        "status": "passed",
        "message": "source task belongs to the same durable Automation session",
    }
    assert admission["checkpoint"]["model_policy"] == "forbid"


@pytest.mark.parametrize("boundary", ["cancelled", "validation_timeout", "authoring_failure", "incomplete_candidate",
                                      "expired_validation", "expired_before_validation", "root_read", "root_incomplete"])
def test_preserved_candidate_preflight_admits_only_retained_validation_boundaries(
    tmp_path: Path,
    boundary: str,
) -> None:
    service = _service(tmp_path)
    task_id = "task.cancelled-after-tests"
    run_root = service.runs_root / task_id
    workspace = run_root / "workspace"
    source = service.dev_scenarios_root / "recipes"
    shutil.copytree(source, workspace / "scenarios" / "recipes")
    LocalSkillFactoryWorker(
        state_dir=service.state_dir,
        repo_root=service.repo_root,
        dev_skills_root=service.dev_skills_root,
        dev_scenarios_root=service.dev_scenarios_root,
        runs_root=service.runs_root,
    )._init_git_workspace(workspace, "realize/cancelled-after-tests")
    (workspace / "scenarios" / "recipes" / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"candidate": True}}),
        encoding="utf-8",
    )
    current_publication = Path(service.workspace_service.scenarios_root) / "recipes"
    shutil.copytree(source, current_publication)
    snapshot = automation_module.capture_source_snapshot(
        state_dir=service.state_dir,
        artifacts=[("scenario", "recipes", source)],
        attachments=[
            (
                "current_publication",
                current_publication,
                "scenarios/recipes/.builder_current_publication",
            )
        ],
        created_at="2026-10-16T00:00:00+00:00",
    )
    (run_root / "input").mkdir(parents=True)
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "task_id": task_id,
                "target": {"type": "scenario", "id": "recipes"},
                "forge": {"source_snapshot": snapshot},
                "realize_request": {
                    "artifacts": {
                        "continuation_contract": automation_module._continuation_contract()
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    failure = {"failure_id": "failure.tests", "stage": "deterministic_validation",
               "message": "Generated project validation failed: packaged pytest timed out"}
    if boundary != "cancelled":
        (run_root / "runtime").mkdir()
        (run_root / "runtime" / "state.json").write_text(json.dumps({
            "status": "failed", "stage": "workspace_preparing" if boundary == "authoring_failure" else "deterministic_validation",
            "error": failure["message"], "classification": {
                "schema": "adaos.builder.failure_classification.v1",
                "candidate_checkpoint_ready": boundary != "incomplete_candidate"}}), encoding="utf-8")
    if boundary.startswith("root_"):
        failure.update(stage="model_execution", failure_class="external_failure",
                       message="ValueError: repair requires successful Root MCP evidence for task_root on hub:sn_demo")
        (run_root / "output").mkdir()
        terminal = "turn.completed" if boundary == "root_read" else "turn.failed"
        (run_root / "output/codex-live.jsonl").write_text(json.dumps({"type": terminal}), encoding="utf-8")
        (run_root / "output/last_message.md").write_text(json.dumps({
            "status": "completed", "report": "Ready for independent validation.", "questions": [],
        }), encoding="utf-8")
    expired = boundary.startswith("expired_")
    if expired:
        (run_root / "runtime" / "state.json").write_text(json.dumps({"status": "cancelled"}))
        if boundary == "expired_validation":
            (run_root / "output").mkdir()
            (run_root / "output" / "test_report.json").write_text(json.dumps({
                "ok": False, "checks": [{"kind": "pytest.packaged", "status": "timeout", "ok": False,
                                          "path": "skills/demo/tests", "timeout_seconds": 60}],
                "errors": ["skills/demo/tests: packaged pytest timed out after 60 seconds: ..."]}))
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "expired" if expired else "cancelled" if boundary == "cancelled" else "failed",
            "expired_at": "2026-10-16T00:02:00+00:00" if expired else None,
            "attempts": 1,
            "cancelled_at": "2026-10-16T00:01:00+00:00",
            "failure_history": [] if expired or boundary == "cancelled" else [failure],
        }
    )
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "task_history": [task_id],
    }

    admission = service._preserved_candidate_admission(
        session,
        source_task_id=task_id,
    )

    if boundary in {"authoring_failure", "incomplete_candidate", "expired_before_validation", "root_incomplete"}:
        assert admission["eligible"] is False
        assert any(item["code"] == "blocking_feedback" for item in admission["blockers"])
        return
    assert admission["eligible"] is True, admission
    checkpoint = admission["checkpoint"]
    assert checkpoint["model_policy"] == "forbid"
    assert checkpoint["reason"] == {"cancelled": "operator_cancelled_revalidation",
                                     "root_read": "terminal_outcome_recovered",
                                     "expired_validation": "expired_validation_timeout"}.get(boundary, "deterministic_validation_failure")
    if expired:
        assert checkpoint["source_expired_at"] == "2026-10-16T00:02:00+00:00"
    if boundary == "cancelled":
        assert checkpoint["source_cancelled_at"] == "2026-10-16T00:01:00+00:00"
        assert checkpoint["cancellation_identity"].startswith("cancelled:")


def test_retry_after_validation_stop_revalidates_without_reapplying_edits(tmp_path, monkeypatch):
    service = _service(tmp_path)
    failure = {"stage": "deterministic_validation", "failure_class": "application_failure",
               "message": "Generated project validation failed: packaged pytest timed out"}
    run = service.runs_root / "task.retained-tests"
    (run / "runtime").mkdir(parents=True)
    (run / "runtime" / "state.json").write_text(json.dumps({
        "status": "failed", "stage": "deterministic_validation", "error": failure["message"],
        "classification": {"schema": "adaos.builder.failure_classification.v1",
                           "candidate_checkpoint_ready": True}}), encoding="utf-8")
    observed = {"status": "failed", "current_task_id": "task.retained-tests", "last_failure": failure}
    monkeypatch.setattr(type(service), "get_session", lambda *_args: observed)
    monkeypatch.setattr(type(service), "refresh_session", lambda _service, value: value)
    calls = []
    def validate(_service, **kwargs):
        calls.append(kwargs)
        return {"status": "automation_queued", "model_policy": "forbid"}
    monkeypatch.setattr(type(service), "validate_preserved_candidate", validate)
    result = service.retry_failed(object_type="scenario", object_id="recipes")
    assert calls == [{"object_type": "scenario", "object_id": "recipes", "source_task_id": "task.retained-tests"}]
    assert result["model_started"] is False and result["retried_unchanged_request"] is True


@pytest.mark.parametrize("mixed_failure", [False, True])
@pytest.mark.parametrize("reuse_profile", [False, True])
def test_retry_prefers_exact_packaged_timeout_report_over_generic_classification(
    tmp_path, monkeypatch, mixed_failure, reuse_profile
):
    service = _service(tmp_path)
    task = "task.packaged-timeout"
    path = "scenarios/recipes/tests"
    message = f"Generated project validation failed: {path}: packaged pytest timed out after 60 seconds:"
    classification = {"schema": "adaos.builder.failure_classification.v1",
                      "candidate_checkpoint_ready": True, "model_rerun_required": True}
    failure = {"stage": "deterministic_validation", "failure_class": "application_failure",
               "message": message, "details": {"classification": classification}}
    run = service.runs_root / task
    (run / "runtime").mkdir(parents=True)
    (run / "output").mkdir()
    (run / "runtime" / "state.json").write_text(json.dumps({
        "status": "failed", "stage": "deterministic_validation", "error": message,
        "classification": classification}), encoding="utf-8")
    checks = [{"path": path, "kind": "pytest.packaged", "status": "timeout",
               "ok": False, "timeout_seconds": 60}]
    errors = [f"{path}: packaged pytest timed out after 60 seconds:"]
    if mixed_failure:
        checks.append({"kind": "source.contract", "path": "scenarios/recipes/webui.json", "ok": False})
        errors.append("source contract changed")
    (run / "output" / "test_report.json").write_text(json.dumps({
        "ok": False, "checks": checks, "errors": errors}), encoding="utf-8")
    profile = {"model": "retained-model", "reasoning_effort": "medium"}
    observed = {"status": "failed", "current_task_id": task, "last_failure": failure,
                "last_execution_brief": "Approved scope", "agent_profile": profile}
    monkeypatch.setattr(type(service), "get_session", lambda *_: observed)
    monkeypatch.setattr(type(service), "refresh_session", lambda _, value: value)
    monkeypatch.setattr(type(service), "_workflow", lambda _:
                        SimpleNamespace(describe=lambda *_: {"active_phase": "automation"}))
    monkeypatch.setattr(type(service), "_save_session", lambda *_: None)
    validation, repair = [], []
    monkeypatch.setattr(type(service), "validate_preserved_candidate",
                        lambda _, **kwargs: validation.append(kwargs) or {"status": "automation_queued", "model_policy": "forbid"})
    monkeypatch.setattr(type(service), "submit_turn",
                        lambda _, **kwargs: repair.append(kwargs) or {"status": "automation_queued"})
    result = service.retry_failed(object_type="scenario", object_id="recipes",
                                  agent_profile=profile if reuse_profile else None)
    if mixed_failure:
        assert not validation and len(repair) == 1
        assert repair[0]["text"] == _UNCHANGED_RETRY_INSTRUCTION
    else:
        assert not repair and validation == [{"object_type": "scenario", "object_id": "recipes", "source_task_id": task}]
        assert result["model_started"] is False and result["model_policy"] == "forbid"


def test_attended_repeat_checks_offer_binds_exact_candidate_and_never_falls_through(tmp_path, monkeypatch):
    service = _service(tmp_path)
    task, failure_id = "task.reviewed", "failure.reviewed"
    path = "scenarios/recipes/tests"
    message = f"Generated project validation failed: {path}: packaged pytest timed out after 60 seconds:"
    classification = {"schema": "adaos.builder.failure_classification.v1",
                      "candidate_checkpoint_ready": True, "model_rerun_required": True}
    failure = {"stage": "deterministic_validation", "failure_class": "application_failure",
               "message": message, "task_id": task, "failure_id": failure_id,
               "details": {"classification": classification}}
    run = service.runs_root / task
    (run / "runtime").mkdir(parents=True)
    (run / "output").mkdir()
    (run / "runtime" / "state.json").write_text(json.dumps({
        "status":"failed", "stage":"deterministic_validation", "error":message,
        "classification":classification}), encoding="utf-8")
    (run / "output" / "test_report.json").write_text(json.dumps({
        "ok":False,"checks":[{"kind":"pytest.packaged","path":path,"ok":False,"status":"timeout","timeout_seconds":60}],
        "errors":[f"{path}: packaged pytest timed out after 60 seconds:"]}),encoding="utf-8")
    session = {"status":"failed","session_id":"automation.scenario.recipes","iteration":2,
        "object_type":"scenario","object_id":"recipes","current_task_id":task,"last_failure":failure,
        "execution_budget":{"max_wall_seconds":600}}
    checkpoint = {"model_policy":"forbid","source_task_id":task,"failure_id":failure_id,
        "candidate_digest":"sha256:"+"a"*64,"source_snapshot_digest":"sha256:"+"b"*64,
        "preflight_digest":"sha256:"+"c"*64}
    monkeypatch.setattr(type(service), "preflight_preserved_candidate", lambda *_args, **kwargs: {
        "session_id":session["session_id"],"iteration":session["iteration"],
        "preflight":{"eligible":True,"checkpoint":checkpoint}})
    monkeypatch.setattr(type(service), "get_session", lambda *_: session)
    monkeypatch.setattr(type(service), "refresh_session", lambda _, value:value)
    offer = service.validation_retry_offer(session)
    schema = json.loads((Path(__file__).resolve().parents[1]/"src/adaos/abi/builder.validation_retry_offer.v1.schema.json").read_text("utf-8"))
    Draft202012Validator(schema).validate(offer)
    assert offer["timeout_seconds"] == 60 and offer["next_timeout_seconds"] == 300
    assert service.validation_retry_offer({**session,"status":"running"}) is None
    assert service.validation_retry_offer({**session,"execution_budget":{"max_wall_seconds":60}}) is None
    calls = []
    monkeypatch.setattr(type(service), "validate_preserved_candidate", lambda _self, **kwargs:
        calls.append(kwargs) or {"ok":True,"status":"automation_queued","model_policy":"forbid"})
    monkeypatch.setattr(type(service), "submit_turn", lambda *_args, **kwargs: pytest.fail("No model retry"))
    for invalid in ({**offer,"candidate_digest":"sha256:"+"d"*64}, {**offer,"iteration":1}):
        with pytest.raises(ValueError, match="offer changed"):
            service.retry_failed(object_type="scenario",object_id="recipes",expected_validation_retry=invalid)
    with pytest.raises(ValueError, match="cannot replace"):
        service.retry_failed(object_type="scenario",object_id="recipes",expected_validation_retry=offer,
                             execution_budget={"max_wall_seconds":900})
    assert not calls
    result = service.retry_failed(object_type="scenario",object_id="recipes",expected_validation_retry=offer)
    assert result["model_started"] is False
    assert calls == [{"object_type":"scenario","object_id":"recipes","source_task_id":task,"validation_timeout_seconds":300}]
    checkpoint["candidate_digest"]="sha256:"+"e"*64
    with pytest.raises(ValueError, match="offer changed"):
        service.retry_failed(object_type="scenario",object_id="recipes",expected_validation_retry=offer)
    assert len(calls)==1


def test_retry_after_typed_source_failure_does_not_select_validation_only(tmp_path, monkeypatch):
    service = _service(tmp_path)
    classification = {
        "schema": "adaos.builder.failure_classification.v1",
        "candidate_checkpoint_ready": True,
        "model_rerun_required": True,
    }
    failure = {
        "stage": "deterministic_validation",
        "failure_class": "application_failure",
        "message": "Generated project validation failed: source boundary rejected a field deletion",
        "details": {"classification": classification},
    }
    run = service.runs_root / "task.source-failure"
    (run / "runtime").mkdir(parents=True)
    (run / "runtime" / "state.json").write_text(json.dumps({
        "status": "failed", "stage": "deterministic_validation",
        "error": failure["message"], "classification": classification,
    }), encoding="utf-8")
    observed = {
        "status": "failed", "current_task_id": "task.source-failure",
        "last_failure": failure, "last_execution_brief": "Approved scope",
    }
    monkeypatch.setattr(type(service), "get_session", lambda *_: observed)
    monkeypatch.setattr(type(service), "refresh_session", lambda _self, value: value)
    monkeypatch.setattr(type(service), "_workflow", lambda _self:
                        SimpleNamespace(describe=lambda *_: {"active_phase": "automation"}))
    monkeypatch.setattr(type(service), "_save_session", lambda *_: None)
    monkeypatch.setattr(type(service), "validate_preserved_candidate",
                        lambda *_args, **_kwargs: pytest.fail("Source failure requires a repair"))
    calls = []
    monkeypatch.setattr(type(service), "submit_turn",
                        lambda _self, **kwargs: calls.append(kwargs) or {"status": "automation_queued"})
    result = service.retry_failed(object_type="scenario", object_id="recipes")
    assert result["retried_unchanged_request"] is True
    assert len(calls) == 1 and calls[0]["text"] == _UNCHANGED_RETRY_INSTRUCTION


@pytest.mark.parametrize("amended", [False, True])
@pytest.mark.parametrize("stage", ["activation", "candidate_materialization", "trial_projection"])
def test_retry_after_dev_activation_failure_reuses_completed_task_only_for_same_reviewed_scope(tmp_path, monkeypatch, amended, stage):
    service = _service(tmp_path)
    task_id = "task.validated"
    issue = {"issue_id": "I-1", "title": "Keep records", "lane": "automation",
             "acceptance_criteria": ["Preserve the original records."], "source_message_ids": ["message.1"],
             "structural_status": "active", "status": "open"}
    prior_change = {"change_id": "CH-1", "issues": [issue]}
    current_change = {"change_set_id": "CH-1", "issues": [
        {**issue, "status": "resolved"},
        *([{"issue_id": "I-2", "title": "Extra check", "lane": "automation",
             "acceptance_criteria": ["New authored requirement."]}] if amended else []),
    ]}
    result = {"task_id": task_id, "commit_hash": "a" * 40}
    session = {
        "status": "failed", "current_task_id": task_id,
        "last_failure": {"stage": stage}, "last_execution_brief": "Approved",
        "last_result": result,
        "task": {"status": "completed", "task_id": task_id, "result": result,
                 "realize_request": {"artifacts": {"change_set": prior_change}}},
        "completion_readiness": {"stage": stage, "task_id": task_id, "ok": False},
    }
    if stage == "trial_projection":
        error = "SourceValidationEnvironmentChanged: Core or test environment changed during validation; package result not reusable"
        session["last_failure"]["message"] = error
        session["completion_readiness"]["error"] = error
    monkeypatch.setattr(type(service), "get_session", lambda *_: session)
    monkeypatch.setattr(type(service), "refresh_session", lambda _self, value: value)
    monkeypatch.setattr(type(service), "_workflow", lambda _self:
                        SimpleNamespace(describe=lambda *_: {"active_phase": "automation", "change": current_change}))
    monkeypatch.setattr(type(service), "_save_session", lambda *_: None)
    calls = []
    monkeypatch.setattr(type(service), "recover_validated_result", lambda _self, **kw:
                        calls.append(("recover", kw)) or {"status": "automation_recovery_queued"})
    monkeypatch.setattr(type(service), "submit_turn", lambda _self, **kw:
                        calls.append(("model", kw)) or {"status": "automation_queued"})
    outcome = service.retry_failed(object_type="scenario", object_id="recipes")
    assert calls[0][0] == ("model" if amended else "recover")
    assert outcome["status"] == ("automation_queued" if amended else "automation_recovery_queued")
    if not amended:
        assert outcome["model_started"] is False


@pytest.mark.parametrize("failure_kind", ["structured_environment", "legacy_environment", "source_tests"])
def test_trial_recovery_offer_distinguishes_changed_environment_from_source_defect(tmp_path, monkeypatch, failure_kind):
    service = _service(tmp_path)
    task_id = "task.validated"
    result = {"task_id": task_id, "commit_hash": "a" * 40}
    change = {"change_id": "CH-1", "issues": [{
        "issue_id": "I-1", "title": "Keep period data", "lane": "automation",
        "acceptance_criteria": ["Preserve existing periods."], "status": "resolved",
    }]}
    error = (
        "SourceValidationTestsFailed: Frozen Project tests failed"
        if failure_kind == "source_tests" else
        "SourceValidationEnvironmentChanged: Core or test environment changed during validation; package result not reusable"
    )
    failure = {"stage": "trial_projection", "message": error}
    if failure_kind == "structured_environment":
        failure["details"] = {
            "reason": "project_source_validation_environment_changed",
            "preserved_task_id": task_id, "model_rerun_required": False,
        }
        # The structured reason remains authoritative when the user-facing
        # message is translated or shortened.
        failure["message"] = "Repeat checks for saved candidate"
    session = {
        "status": "failed", "current_task_id": task_id, "last_result": result,
        "task": {"task_id": task_id, "status": "completed", "result": result,
                 "realize_request": {"artifacts": {"change_set": change}}},
        "completion_readiness": {"stage": "trial_projection", "task_id": task_id,
                                 "ok": False, "error": error},
        "last_failure": failure,
    }
    monkeypatch.setattr(type(service), "_workflow", lambda _self:
                        SimpleNamespace(describe=lambda *_: {"change": change}))
    offer = service.retained_recovery_offer("scenario", "recipes", session=session)
    if failure_kind == "source_tests":
        assert offer is None
    else:
        assert offer["task_id"] == task_id and offer["model_policy"] == "forbid"
        assert offer["recovery_command"] == "recover_validated_result"
        assert offer["failed_stage"] == "trial_projection"


def test_changed_trial_validation_gate_does_not_request_source_repair(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setattr(type(service), "_workflow", lambda self:
                        SimpleNamespace(describe=lambda *_: {}))
    error = "SourceValidationEnvironmentChanged: Core or test environment changed during validation; package result not reusable"
    session = {
        "object_type": "scenario", "object_id": "recipes", "current_task_id": "task.validated",
        "completion_readiness": {"stage": "trial_projection", "error": error},
        "last_failure": {"stage": "trial_projection", "message": error},
    }
    report = service._report_publication_gate_failure(session, gate="trial_projection", error=error)
    ticket = report["ticket"]
    assert ticket["policy"]["run_policy"] == "retry_validation"
    assert ticket["policy"]["autonomous_repair_eligible"] is False
    assert ticket["policy"]["design_time_fixable"] is False
    assert ticket["metadata"]["requires_user_action"] is False
    assert ticket["metadata"]["validation_recovery"]["model_rerun_required"] is False


@pytest.mark.parametrize("changed", [False, True])
def test_signed_forge_recovery_cannot_fall_through_to_model_retry(tmp_path, monkeypatch, changed):
    service = _service(tmp_path)
    task_id = "task.validated"
    result = {"task_id": task_id, "commit_hash": "a" * 40}
    session = {
        "status": "failed", "current_task_id": task_id, "change_id": "checkpoint-original",
        "task": {"task_id": task_id, "status": "completed", "result": result},
        "last_result": result,
        "last_failure": {"stage": "forge_checkpoint", "details": {
            "preserved_task_id": task_id, "recovery_command": "reconcile_checkpoint", "model_rerun_required": False}},
        "completion_readiness": {"task_id": task_id, "stage": "forge_checkpoint", "ok": False,
                                 "vcs_checkpoints": [{"ok": False, "recovery": {"write_outcome": "not_started"}}]},
    }
    offer = service.retained_recovery_offer("scenario", "recipes", session=session)
    assert offer["task_id"] == task_id and offer["model_policy"] == "forbid"
    assert offer["write_outcome"] == "not_started"
    if changed:
        session["current_task_id"] = "task.other"
    monkeypatch.setattr(type(service), "get_session", lambda *_: session)
    calls = []
    monkeypatch.setattr(type(service), "reconcile_checkpoint", lambda _self, **kw:
                        calls.append(kw) or {"status": "automation_recovery_queued"})
    monkeypatch.setattr(type(service), "submit_turn", lambda *_a, **_kw: pytest.fail("New model work is forbidden"))
    if changed:
        with pytest.raises(ValueError, match="retained recovery changed"):
            service.retry_failed(object_type="scenario", object_id="recipes", expected_retained_recovery=offer)
        assert calls == []
    else:
        receipt = service.retry_failed(object_type="scenario", object_id="recipes", expected_retained_recovery=offer)
        assert receipt["model_started"] is False
        assert calls[0]["expected_retained_recovery"] == offer


@pytest.mark.parametrize("retained_scope", [False, True])
@pytest.mark.parametrize("repair", [False, True])
def test_preserved_candidate_validation_submits_successor_with_no_model_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retained_scope: bool,
    repair: bool,
) -> None:
    service = _service(tmp_path)
    checkpoint = {
        "mode": "validate_preserved_candidate",
        "model_policy": "forbid",
        "source_task_id": "task.iteration-12",
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "preflight_preserved_candidate",
        lambda _self, **_kwargs: {
            "ok": True,
            "session_id": "automation.scenario.recipes",
            "iteration": 14,
            "preflight": {"eligible": True, "checkpoint": checkpoint},
        },
    )
    submitted: list[dict] = []
    ui = {"reason": "Approved technical UI correction", "source_message_ids": ["message:approval"]}
    companions = {"sources": {"recipes_control_skill": "sha256:baseline"},
                  "reason": "Approved companion migration", "source_message_ids": ["message:approval"]}
    monkeypatch.setattr(BuilderAutomationService, "get_session", lambda *_args, **_kwargs:
        {"ui_change_authorization": ui, "companion_manifest_authorization": companions} if retained_scope else None)
    monkeypatch.setattr(
        BuilderAutomationService,
        "submit_turn",
        lambda _self, **kwargs: submitted.append(dict(kwargs))
        or {"ok": True, "status": "automation_queued"},
    )

    brief = {"schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
             "repair_hints": {"target_files": ["scenarios/recipes/webui.json"],
                              "structured_edits": {"schema": "adaos.builder.structured_edit_set.v1",
                                  "operations": [{"op": "json_replace", "path": "scenarios/recipes/webui.json",
                                                  "pointer": "/label", "expected": "old", "value": "new"}]}}}
    result = service.validate_preserved_candidate(
        object_type="scenario",
        object_id="recipes",
        source_task_id="task.iteration-12",
        **({"repair_brief": brief} if repair else {}),
    )

    assert result["status"] == "automation_queued"
    assert result["model_policy"] == "forbid"
    assert submitted == [
        {
            "text": json.dumps(brief, ensure_ascii=False) if repair else automation_module._PRESERVED_VALIDATION_INSTRUCTION,
            "object_type": "scenario",
            "object_id": "recipes",
            "expected_session_id": "automation.scenario.recipes",
            "expected_iteration": 14,
            "_continuation_checkpoint_override": checkpoint,
            **({"ui_change_authorization": ui, "companion_manifest_changes": {
                "skill_ids": ["recipes_control_skill"], "reason": companions["reason"],
                "source_message_ids": companions["source_message_ids"]}} if retained_scope else {}),
        }
    ]


def test_preserved_timeout_retry_grows_only_within_the_original_execution_budget(tmp_path, monkeypatch):
    service = _service(tmp_path)
    checkpoint = {"mode": "validate_preserved_candidate", "model_policy": "forbid", "source_task_id": "task.tests"}
    monkeypatch.setattr(type(service), "preflight_preserved_candidate", lambda *_args, **_kwargs: {
        "session_id": "automation.scenario.recipes", "preflight": {"eligible": True, "checkpoint": checkpoint}})
    monkeypatch.setattr(type(service), "get_session", lambda *_args: {"execution_budget": {"max_wall_seconds": 100}})
    monkeypatch.setattr(automation_module, "retained_test_timeout_seconds", lambda _path: 60)
    calls = []
    monkeypatch.setattr(type(service), "submit_turn", lambda _self, **kwargs: calls.append(kwargs) or {})
    response = service.validate_preserved_candidate(object_type="scenario", object_id="recipes")
    budget = calls[0]["_continuation_checkpoint_override"]["validation_budget"]
    assert response["model_policy"] == "forbid"
    assert budget["packaged_pytest_wall_seconds"] == budget["execution_max_wall_seconds"] == 100


def test_reviewed_manifest_keeps_the_preserved_source_reason(tmp_path, monkeypatch):
    service = _service(tmp_path)
    checkpoint = {"mode": "validate_preserved_candidate", "model_policy": "forbid", "source_task_id": "task.tests",
                  "reason": "blocking_development_feedback", "preflight_digest": "sha256:reviewed"}
    monkeypatch.setattr(type(service), "preflight_preserved_candidate", lambda *_args, **_kwargs: {
        "session_id": "automation.scenario.recipes", "preflight": {
            "eligible": True, "checkpoint": checkpoint, "manifest_scope_review_available": True,
        }})
    monkeypatch.setattr(type(service), "get_session", lambda *_args: None)
    calls = []
    monkeypatch.setattr(type(service), "submit_turn", lambda _self, **kwargs: calls.append(kwargs) or {})

    service.validate_preserved_candidate(object_type="scenario", object_id="recipes",
                                        reviewed_manifest_preflight=checkpoint["preflight_digest"])

    assert calls[0]["_continuation_checkpoint_override"] == {**checkpoint, "allow_large_manifest_rewrite": True}


def test_preserved_candidate_repair_refuses_model_brief(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with pytest.raises(ValueError, match="bounded structured edits"):
        service.validate_preserved_candidate(object_type="scenario", object_id="recipes",
                                            repair_brief={"summary": "ask a model"})


def test_publication_gate_reuses_related_failed_task_candidate_across_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    source_task_id = "task.failed-publication-gate"
    run_root = service.runs_root / source_task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "target": {"type": "skill", "id": "demo_metrics_skill"},
                    "artifacts": {"continuation_contract": continuation_contract},
                    "constraints": {
                        "exact_changed_paths": ["skills/demo_metrics_skill/skill.yaml"]
                    },
                    "links": {
                        "development_ticket_id": "dticket.parent",
                        "development_ticket_history_ids": [
                            "dticket.user",
                            "dticket.parent",
                        ],
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": source_task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.validation",
                    "message": "Generated project validation failed: pytest.failed",
                }
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["skills/demo_metrics_skill/skill.yaml"],
    )
    session = {
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "links": {
            "development_ticket_source": "builder_publication_gate",
            "development_ticket_gate_parent_task_id": source_task_id,
            "development_ticket_gate_parent_ticket_ids": ["dticket.parent"],
        },
    }

    checkpoint = service._trusted_publication_gate_continuation_checkpoint(session)

    assert checkpoint is not None
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["failure_id"] == "failure.validation"
    assert checkpoint["reason"] == "publication_gate_validation_failure"
    assert checkpoint["source_changed_paths"] == [
        "skills/demo_metrics_skill/skill.yaml"
    ]
    session["links"]["development_ticket_gate_parent_ticket_ids"] = [
        "dticket.unrelated"
    ]
    assert service._trusted_publication_gate_continuation_checkpoint(session) is None


def test_continuation_candidate_paths_expand_the_exact_repair_envelope() -> None:
    merged = automation_module._repair_hints_with_continuation_paths(
        {
            "target_files": ["skills/demo/tests/test_manifest.py"],
            "max_changed_files": 1,
        },
        {
            "source_changed_paths": [
                "skills/demo/skill.yaml",
                "skills/demo/tests/test_manifest.py",
            ]
        },
    )

    assert merged["target_files"] == [
        "skills/demo/tests/test_manifest.py",
        "skills/demo/skill.yaml",
    ]
    assert merged["max_changed_files"] == 2


def test_structured_repair_can_reuse_project_validation_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    checkpoint = {
        "mode": "validate_preserved_candidate",
        "reason": "deterministic_validation_failure",
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_budget_continuation_checkpoint",
        lambda self, session: dict(checkpoint),
    )

    selected = service._qualified_continuation_checkpoint(
        {
            "implementation_brief": json.dumps(
                {
                    "repair_hints": {
                        "structured_edits": {
                            "schema": "adaos.builder.structured_edits.v1",
                            "operations": [{"op": "replace_text"}],
                        }
                    }
                }
            )
        }
    )

    assert selected == checkpoint


def test_structured_gate_repair_prefers_authoritative_parent_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    gate_checkpoint = {
        "mode": "validate_preserved_candidate",
        "reason": "publication_gate_validation_failure",
        "source_task_id": "task.gate-parent",
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_trusted_publication_gate_continuation_checkpoint",
        lambda self, session: dict(gate_checkpoint),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_budget_continuation_checkpoint",
        lambda self, session: {
            "mode": "validate_preserved_candidate",
            "reason": "deterministic_validation_failure",
            "source_task_id": "task.partial-child",
        },
    )

    selected = service._qualified_continuation_checkpoint(
        {
            "implementation_brief": json.dumps(
                {
                    "repair_hints": {
                        "structured_edits": {
                            "operations": [{"op": "replace_text"}],
                        }
                    }
                }
            )
        }
    )

    assert selected == gate_checkpoint


@pytest.mark.parametrize(
    "message",
    [
        "Codex token budget exceeded: observed 50001 of 45000 tokens.",
        "Codex token safety cap exceeded: observed 2031327 of 2000000 billable_tokens tokens.",
    ],
)
def test_budget_continuation_preserves_changed_candidate_at_every_token_boundary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    service = _service(tmp_path)
    task_id = "task.changed-budget-candidate"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    (run_root / "runtime").mkdir(parents=True)
    (run_root / "runtime" / "codex-final.md").write_text(
        '{"status":"completed","report":"candidate ready","questions":[]}',
        encoding="utf-8",
    )
    continuation_contract = automation_module._continuation_contract()
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {"failure_id": "failure.budget", "message": message}
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["scenarios/demo/webui.json"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id}
    )

    assert checkpoint is not None
    assert checkpoint["mode"] == "validate_preserved_candidate"
    assert checkpoint["source_task_id"] == task_id
    assert checkpoint["reason"] == "codex_token_budget_exceeded"


def test_budget_continuation_resumes_candidate_without_completed_model_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    task_id = "task.incomplete-budget-candidate"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    continuation_contract = automation_module._continuation_contract()
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {"continuation_contract": continuation_contract}
                }
            }
        ),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.incomplete-budget",
                    "message": (
                        "Codex token safety cap exceeded: observed 3898666 of "
                        "3840000 billable_tokens tokens."
                    ),
                }
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda _run_root: ["scenarios/demo/webui.json"],
    )

    checkpoint = service._budget_continuation_checkpoint(
        {"current_task_id": task_id}
    )

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == task_id
    assert checkpoint["reason"] == "codex_token_budget_exceeded"
    assert checkpoint["source_continuation_contract"] == continuation_contract


def test_budget_continuation_recovers_candidate_across_clean_platform_descendants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    source_task_id = "task.incomplete-candidate"
    failed_resume_id = "task.platform-failure"
    cancelled_resume_id = "task.cancelled-retry"
    continuation_contract = automation_module._continuation_contract()
    source_run = service.runs_root / source_task_id
    (source_run / "workspace" / ".git").mkdir(parents=True)
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "scenario", "id": "demo"},
                "realize_request": {
                    "links": {"automation_session_id": "automation.scenario.demo"},
                    "artifacts": {
                        "continuation_contract": continuation_contract
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    for task_id in (failed_resume_id, cancelled_resume_id):
        (service.runs_root / task_id / "workspace" / ".git").mkdir(parents=True)
    tasks = {
        source_task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.budget",
                    "message": (
                        "Codex token safety cap exceeded: observed 3898666 of "
                        "3840000 billable_tokens tokens."
                    ),
                }
            ],
        },
        failed_resume_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.platform",
                    "stage": "workspace_preparing",
                    "failure_class": "platform_failure",
                    "message": "accepted semantic UI surface is temporarily incomplete",
                }
            ],
        },
        cancelled_resume_id: {
            "status": "cancelled",
            "cancellation_requested": True,
            "cancelled_at": "2026-11-04T01:00:00+00:00",
            "failure_history": [],
        },
    }
    service.factory = SimpleNamespace(read_task=lambda task_id: tasks[task_id])
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda run_root: run_root.name == source_task_id,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda run_root: (
            ["scenarios/demo/webui.json"]
            if run_root.name == source_task_id
            else []
        ),
    )
    clean_descendants = {failed_resume_id, cancelled_resume_id}
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_is_clean",
        lambda run_root: run_root.name in clean_descendants,
    )
    restored_descendants: set[str] = set()
    monkeypatch.setattr(
        automation_module,
        "_restored_candidate_matches_checkpoint",
        lambda *, materialized_run_root, **_kwargs: (
            materialized_run_root.name in restored_descendants
        ),
    )
    checkpoint_receipt = {
        "schema": "adaos.builder.automation_continuation_checkpoint.v1",
        "mode": "resume_preserved_candidate",
        "source_task_id": source_task_id,
        "failure_id": "failure.budget",
        "reason": "codex_token_budget_exceeded",
        "source_changed_paths": ["scenarios/demo/webui.json"],
        "source_continuation_contract": continuation_contract,
        "continuation_contract": continuation_contract,
        "resumed_by_task_id": failed_resume_id,
    }
    session = {
        "session_id": "automation.scenario.demo",
        "object_type": "scenario",
        "object_id": "demo",
        "current_task_id": cancelled_resume_id,
        "task_history": [
            source_task_id,
            failed_resume_id,
            cancelled_resume_id,
        ],
        "continuation_history": [checkpoint_receipt],
    }

    checkpoint = service._budget_continuation_checkpoint(session)

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["trigger_failure_id"] == "failure.platform"
    assert checkpoint["recovered_through_task_ids"] == [
        failed_resume_id,
        cancelled_resume_id,
    ]

    tasks[source_task_id]["failure_history"] = [
        {
            "failure_id": "failure.validation",
            "stage": "deterministic_validation",
            "message": (
                "RuntimeError: Generated project validation failed: accepted "
                "semantic UI surface is incomplete"
            ),
            "details": {
                "classification": {
                    "schema": "adaos.builder.failure_classification.v1",
                    "model_rerun_required": True,
                }
            },
        }
    ]
    checkpoint_receipt.update(
        mode="validate_preserved_candidate",
        failure_id="failure.validation",
        reason="deterministic_validation_failure",
    )
    checkpoint = service._budget_continuation_checkpoint(session)

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["trigger_failure_id"] == "failure.platform"

    tasks[source_task_id]["failure_history"] = [
        {
            "failure_id": "failure.interrupted",
            "stage": "model_execution",
            "failure_class": "platform_failure",
            "message": "Worker supervisor stopped before Codex turn completed",
            "details": {
                "classification": {
                    "schema": "adaos.builder.failure_classification.v1",
                    "failure_class": "platform_failure",
                    "model_rerun_required": True,
                    "recovery_mode": "resume_preserved_candidate",
                }
            },
        }
    ]
    checkpoint_receipt.update(
        mode="resume_preserved_candidate",
        failure_id="failure.interrupted",
        reason="interrupted_model_execution",
    )
    checkpoint = service._budget_continuation_checkpoint(session)

    assert checkpoint is not None
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["trigger_failure_id"] == "failure.platform"

    checkpoint_receipt["reason"] = "blocking_development_feedback"
    checkpoint = service._budget_continuation_checkpoint(session)
    assert checkpoint is not None
    assert checkpoint["reason"] == "interrupted_model_execution"

    tasks[source_task_id]["failure_history"] = [
        {
            "failure_id": "failure.manifest",
            "stage": "deterministic_validation",
            "message": "large declarative manifest rewrite is not admitted",
        }
    ]
    checkpoint_receipt.update(
        failure_id="failure.manifest", reason="blocking_development_feedback",
        allow_large_manifest_rewrite=False,
    )
    checkpoint = service._budget_continuation_checkpoint(session)
    assert checkpoint is not None
    assert checkpoint["source_task_id"] == source_task_id
    assert checkpoint["reason"] == "manifest_scope_requalified_after_guard"
    assert checkpoint["allow_large_manifest_rewrite"] is True

    clean_descendants.remove(failed_resume_id)
    restored_descendants.add(failed_resume_id)
    assert service._budget_continuation_checkpoint(session) is not None
    restored_descendants.clear()
    assert service._budget_continuation_checkpoint(session) is None

    restored_descendants.add(failed_resume_id)
    tasks[cancelled_resume_id] = {
        "status": "completed",
        "result": {
            "provenance": {"execution_strategy": "core_capability_escalation"},
            "no_source_change": True, "changed_paths": [],
            "development_escalations": [{"kind": "core_capability_request"}],
        },
    }
    assert service._budget_continuation_checkpoint(session) is None
    restored_descendants.add(cancelled_resume_id)
    recovered = service._budget_continuation_checkpoint(session)
    assert recovered and recovered["source_task_id"] == source_task_id
    old_contract = {**continuation_contract, "sdk_contract_digest": "sha256:previous"}
    checkpoint_receipt["continuation_contract"] = old_contract
    assert service._budget_continuation_checkpoint(session) is None
    checkpoint_receipt["resumed_by_task_id"] = cancelled_resume_id
    upgraded = service._budget_continuation_checkpoint(session)
    assert upgraded and upgraded["source_task_id"] == source_task_id
    assert upgraded["continuation_contract"] == continuation_contract
    checkpoint_receipt["continuation_contract"] = {**old_contract, "standard_prompt_version": "other"}
    assert service._budget_continuation_checkpoint(session) is None
    checkpoint_receipt["continuation_contract"] = continuation_contract
    tasks[cancelled_resume_id]["result"]["changed_paths"] = ["other.py"]
    assert service._budget_continuation_checkpoint(session) is None


def test_platform_retry_does_not_regress_past_later_completed_model_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    lineage_root_id = "task.lineage-root"
    regressive_source_id = "task.regressive-copy"
    completed_candidate_id = "task.completed-generation"
    current_task_id = "task.current-platform-failure"
    continuation_contract = automation_module._continuation_contract()

    regressive_run = service.runs_root / regressive_source_id
    completed_run = service.runs_root / completed_candidate_id
    for run_root in (regressive_run, completed_run):
        (run_root / "workspace" / ".git").mkdir(parents=True)
        (run_root / "input").mkdir(parents=True)
    (regressive_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_checkpoint": {
                            "source_task_id": lineage_root_id,
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (completed_run / "runtime").mkdir()
    (completed_run / "runtime" / "codex-final.md").write_text(
        "completed generation", encoding="utf-8"
    )
    (completed_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_contract": continuation_contract,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    tasks = {
        completed_candidate_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.validation",
                    "stage": "deterministic_validation",
                    "message": "Generated project validation failed: activation mismatch",
                    "details": {
                            "classification": {
                                "schema": "adaos.builder.failure_classification.v1",
                                "model_rerun_required": True,
                            }
                    },
                }
            ],
        }
    }
    service.factory = SimpleNamespace(read_task=tasks.__getitem__)
    monkeypatch.setattr(
        type(service),
        "_task_belongs_to_durable_session",
        lambda _self, *_args: True,
    )
    monkeypatch.setattr(
        type(service),
        "_request_matches_current_prototype_acceptance",
        lambda _self, *_args: True,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda run_root: run_root.name == completed_candidate_id,
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_changed_paths",
        lambda run_root: (
            ["projects/demo/project.yaml", "skills/demo/skill.yaml"]
            if run_root.name == completed_candidate_id
            else ["skills/demo/skill.yaml"]
        ),
    )

    checkpoint = service._prefer_latest_model_completed_candidate(
        {
            "task_history": [
                lineage_root_id,
                completed_candidate_id,
                regressive_source_id,
                current_task_id,
            ]
        },
        current_task_id=current_task_id,
        inherited={
            "source_task_id": regressive_source_id,
            "failure_id": "failure.platform",
            "source_changed_paths": ["skills/demo/skill.yaml"],
        },
    )

    assert checkpoint["source_task_id"] == completed_candidate_id
    assert checkpoint["mode"] == "resume_preserved_candidate"
    assert checkpoint["reason"] == "deterministic_validation_failure"
    assert checkpoint["recovered_from_regressive_task_id"] == regressive_source_id
    assert checkpoint["source_changed_paths"] == [
        "projects/demo/project.yaml",
        "skills/demo/skill.yaml",
    ]


def test_budget_continuation_skips_unchanged_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    task_id = "task.empty-budget-candidate"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    (run_root / "input" / "assignment.json").write_text("{}", encoding="utf-8")
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {"message": "Codex token budget exceeded: observed 11 of 10 tokens."}
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: False,
    )

    assert service._budget_continuation_checkpoint({"current_task_id": task_id}) is None


def test_budget_continuation_rejects_stale_prompt_and_sdk_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    task_id = "task.stale-contract-candidate"
    run_root = service.runs_root / task_id
    (run_root / "workspace" / ".git").mkdir(parents=True)
    (run_root / "input").mkdir(parents=True)
    (run_root / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "realize_request": {
                    "artifacts": {
                        "continuation_contract": {
                            **automation_module._continuation_contract(),
                            "standard_prompt_version": "stale/1",
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {"message": "Codex token budget exceeded: observed 11 of 10 tokens."}
            ],
        }
    )
    monkeypatch.setattr(
        automation_module,
        "_preserved_candidate_has_changes",
        lambda _run_root: True,
    )

    assert service._budget_continuation_checkpoint({"current_task_id": task_id}) is None


@pytest.mark.parametrize("session_status", ["failed", "cancelled"])
def test_failed_dev_ticket_resume_updates_brief_before_submitting_continuation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_status: str,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.skill.demo",
            "object_type": "skill",
            "object_id": "demo",
            "status": session_status,
            "implementation_brief": "stale brief",
            "links": {"development_ticket_id": "dticket.demo"},
            "created_at": "2026-09-01T00:00:00+00:00",
            "updated_at": "2026-09-01T00:00:00+00:00",
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda _service, session: session,
    )
    submitted: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "submit_turn",
        lambda _service, **kwargs: submitted.append(dict(kwargs))
        or {"ok": True, "status": "automation_queued"},
    )

    result = service.resume_failed_dev_ticket_repair(
        object_type="skill",
        object_id="demo",
        implementation_brief="requalified brief",
        links={
            "development_ticket_id": "dticket.demo",
            "builder_repair_id": "repair.demo",
        },
        execution_budget={"max_tokens": 45000, "max_wall_seconds": 600},
    )

    updated = service.get_session("skill", "demo")
    assert updated is not None
    assert updated["implementation_brief"] == "requalified brief"
    assert updated["links"]["builder_repair_id"] == "repair.demo"
    assert submitted[0]["text"] == "requalified brief"
    assert submitted[0]["execution_budget"]["max_tokens"] == 45000
    assert result["resumed_failed_dev_ticket"] is True


@pytest.mark.parametrize("failed_task", [None, "task.current", "task.other"])
def test_core_unblocked_dev_ticket_resume_reuses_waiting_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_task: str | None,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.skill.demo",
            "object_type": "skill",
            "object_id": "demo",
            "status": "waiting_for_core",
            "implementation_brief": "blocked brief",
            "current_task_id": "task.current",
            "links": {"development_ticket_id": "dticket.demo"},
            "created_at": "2026-09-01T00:00:00+00:00",
            "updated_at": "2026-09-01T00:00:00+00:00",
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda _service, session: session,
    )
    submitted: list[dict] = []
    transitions: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda _service: SimpleNamespace(
            lifecycle_state=lambda *_: {"active_phase": "automation", "automation": {
                "status": "failed" if failed_task else "in_progress", "head_task_id": failed_task,
            }},
            transition=lambda *args, **kwargs: transitions.append((args, kwargs))
        ),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "submit_turn",
        lambda _service, **kwargs: (
            submitted.append(
                {
                    **dict(kwargs),
                    "workflow_transition_count": len(transitions),
                }
            )
            or {"ok": True, "status": "automation_queued"}
        ),
    )

    result = service.resume_waiting_for_core_dev_ticket_repair(
        object_type="skill",
        object_id="demo",
        implementation_brief="unblocked brief",
        links={
            "development_ticket_id": "dticket.demo",
            "builder_repair_id": "repair.demo",
        },
        execution_budget={"max_tokens": 24000, "max_wall_seconds": 600},
    )

    updated = service.get_session("skill", "demo")
    assert updated is not None
    assert updated["implementation_brief"] == "unblocked brief"
    assert updated["links"]["builder_repair_id"] == "repair.demo"
    expected_transition = [
        (
            ("skill", "demo", "automation_failed"),
            {
                "actor": "builder.automation",
                "reason": (
                    "the governed Core capability is available; supersede the "
                    "blocked attempt"
                ),
                "metadata": {
                    "task_id": "task.current",
                    "change_id": None,
                    "error": "waiting_for_core_resolved",
                },
            },
        )
    ]
    assert transitions == ([] if failed_task == "task.current" else expected_transition)
    assert submitted[0]["text"] == "unblocked brief"
    assert submitted[0]["workflow_transition_count"] == int(failed_task != "task.current")
    assert submitted[0]["execution_budget"]["max_tokens"] == 24000
    assert result["resumed_core_unblocked_dev_ticket"] is True


def test_publisher_continuation_inherits_actual_wall_time_and_preserves_its_token_limit():
    from adaos.services.builder.automation import _continuation_execution_budget
    from adaos.services.skill_factory import DEFAULT_TASK_TIMEOUT_SECONDS
    budget = {"source": "publisher_iteration", "max_tokens": 300000}
    session = {"execution_budget": budget, "current_task_id": "t1", "task": {"task_id": "t1", "timeout_seconds": 900}}
    continued = _continuation_execution_budget(budget, session)
    assert continued["max_wall_seconds"] == 900 and continued["max_model_tokens"] == 300000
    assert _continuation_execution_budget(budget, {})["max_wall_seconds"] == DEFAULT_TASK_TIMEOUT_SECONDS
    assert _continuation_execution_budget({**budget, "max_wall_seconds": 600}, session)["max_wall_seconds"] == 600
    with pytest.raises(ValueError, match="between 60 and 86400"):
        _continuation_execution_budget({**budget, "max_wall_seconds": 0}, session)


def test_terminal_codex_usage_reports_live_budget_estimate(tmp_path: Path) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []
    service.codex_usage_reporter = lambda event: (
        calls.append(dict(event))
        or {
            "ok": True,
            "duplicate": False,
            "event": {"event_id": "codex_usage_estimated"},
        }
    )
    run_root = tmp_path / "run"
    runtime_root = run_root / "runtime"
    runtime_root.mkdir(parents=True)
    journal = runtime_root / "codex-events.jsonl"
    journal.write_text(
        '{"type":"item.completed","item":{"type":"command_execution"}}\n',
        encoding="utf-8",
    )
    (runtime_root / "codex-token-budget.json").write_text(
        json.dumps(
            {
                "status": "exceeded",
                "usage": {
                    "accuracy": "estimated",
                    "input_tokens": 125000,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "model_tokens": 125000,
                },
            }
        ),
        encoding="utf-8",
    )
    session = {
        "session_id": "automation.skill.demo",
        "object_type": "skill",
        "object_id": "demo",
        "current_task_id": "task.estimated",
        "updated_at": "2026-08-31T12:00:00+00:00",
        "local_run": {"path": str(run_root), "events_path": str(journal)},
    }

    result = service._report_terminal_codex_usage(session, task_status="failed")

    assert calls[0]["accuracy"] == "estimated"
    assert calls[0]["total_tokens"] == 125000
    assert result["codex_usage_accounting"]["accuracy"] == "estimated"
    assert result["codex_usage_accounting"]["status"] == "reported"


def test_followup_turn_can_replace_bounded_execution_budget(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        execution_budget={
            "schema": "adaos.builder.execution_budget.v1",
            "source": "test.initial",
            "max_model_tokens": 120000,
            "max_billable_tokens": 2000000,
            "token_budget_metric": "fresh_plus_output",
            "max_wall_seconds": 1200,
        },
    )

    followed = service.submit_turn(
        text="Continue from acceptance evidence with a bounded validation pass.",
        object_type="scenario",
        object_id="recipes",
        execution_budget={
            "source": "test.continuation",
            "max_model_tokens": 200000,
            "token_budget_metric": "fresh_plus_output",
            "max_wall_seconds": 1800,
        },
    )

    session = followed["session"]
    assert session["execution_budget"]["max_model_tokens"] == 200000
    assert session["execution_budget"]["max_billable_tokens"] == 3200000
    assert session["execution_budget_history"][-1]["max_model_tokens"] == 120000
    assert session["execution_budget_history"][-1]["max_billable_tokens"] == 2000000
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == session["current_task_id"]
    )
    assert (
        task["realize_request"]["artifacts"]["execution_budget"]["max_model_tokens"]
        == 200000
    )
    assert (
        task["realize_request"]["artifacts"]["execution_budget"]
        ["max_billable_tokens"]
        == 3200000
    )
    assert task["realize_request"]["artifacts"]["context_projection"]["change"][
        "issues"
    ] == []


def test_followup_acceptance_uses_current_explicit_requirements(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
    )

    followed = service.submit_turn(
        text=(
            "Validate the existing implementation.\n\n"
            "Acceptance requirements:\n"
            "1. Search uses the admitted provider.\n"
            "2. Empty results remain visible.\n\n"
            "Do not publish."
        ),
        object_type="scenario",
        object_id="recipes",
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )
    checks = task["realize_request"]["acceptance"]["checks"]
    assert "Search uses the admitted provider." in checks
    assert "Empty results remain visible." in checks
    assert all("old" not in item.lower() for item in checks)


def test_development_feedback_retry_preserves_failed_brief_and_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    failed_brief = (
        "Implement the admitted fleet inventory provider.\n\n"
        "Acceptance requirements:\n"
        "1. Inventory is read through the public SDK.\n"
        "2. The Project declares external_provider.use.\n\n"
        "Do not publish stable."
    )
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=failed_brief,
    )
    session = service.get_session("scenario", "recipes")
    session["status"] = "failed"
    session["last_execution_brief"] = failed_brief
    session["last_failure"] = {
        "stage": "development_feedback",
        "failure_class": "capability_blocked",
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda _self, value: dict(value),
    )

    followed = service.submit_turn(
        text="Resume now that the missing SDK context is admitted.",
        object_type="scenario",
        object_id="recipes",
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )
    request = task["realize_request"]
    assert request["artifacts"]["implementation_brief"] == failed_brief
    assert request["artifacts"]["iteration_instruction"] == (
        "Resume now that the missing SDK context is admitted."
    )
    assert "Inventory is read through the public SDK." in request["acceptance"][
        "checks"
    ]
    assert "The Project declares external_provider.use." in request[
        "acceptance"
    ]["checks"]


def test_requalified_ticket_replaces_failed_source_scope(tmp_path, monkeypatch):
    service = _service(tmp_path)
    old = "Repair the scan worker"
    service.start_from_execute(object_type="scenario", object_id="recipes", implementation_brief=old)
    session = service.get_session("scenario", "recipes")
    ticket = "dticket.scan"
    session.update(status="failed", last_execution_brief=old,
                   last_failure={"stage": "development_feedback"}, links={"development_ticket_id": ticket})
    service._save_session(session)
    monkeypatch.setattr(BuilderAutomationService, "refresh_session", lambda _self, value: dict(value))
    revised = json.dumps({"schema":"adaos.dev_ticket.autonomous_repair_brief.v1", "ticket_id":ticket,
                          "summary":old, "repair_hints":{"profile":"project_batch",
                          "target_files":["scenarios/recipes/worker.py", "scenarios/recipes/repository.py"],
                          "acceptance_checks":["Reclaim the existing journal entry on restart."]}})
    reply = service.resume_failed_dev_ticket_repair(object_type="scenario", object_id="recipes",
            implementation_brief=revised, links={"development_ticket_id":ticket})
    task = service.factory.read_task(reply["session"]["current_task_id"])
    assert task["realize_request"]["artifacts"]["implementation_brief"] == revised


def test_deterministic_repair_supersedes_feedback_brief_and_continuation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    failed_brief = "Implement the previously admitted source with a model."
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=failed_brief,
    )
    session = service.get_session("scenario", "recipes")
    session["status"] = "failed"
    session["last_execution_brief"] = failed_brief
    session["last_failure"] = {
        "stage": "development_feedback",
        "failure_class": "capability_blocked",
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda _self, value: dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_qualified_continuation_checkpoint",
        lambda _self, _session: {
            "mode": "resume_materialized_candidate",
            "source_task_id": "task.failed-model-run",
        },
    )
    source = service.dev_scenarios_root / "recipes" / "webui.json"
    raw = source.read_bytes()
    relative = "scenarios/recipes/webui.json"
    instruction = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "ticket_id": "dticket.validation-only",
            "summary": "Validate the source already repaired in DEV.",
            "repair_hints": {
                "profile": "surgical_ui",
                "validation_only": True,
                "target_files": [relative],
                "source_preconditions": [
                    {
                        "path": relative,
                        "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(),
                        "size": len(raw),
                    }
                ],
                "requires_root_mcp": False,
            },
        },
        sort_keys=True,
    )

    followed = service.submit_turn(
        text=instruction,
        object_type="scenario",
        object_id="recipes",
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )
    request = task["realize_request"]
    assert request["artifacts"]["implementation_brief"] == instruction
    assert request["artifacts"].get("continuation_checkpoint") is None
    assert request["artifacts"]["repair_hints"]["validation_only"] is True
    assert request["constraints"]["mode"] == "dev_ticket_repair"


def test_development_feedback_retry_discards_brief_from_older_prototype(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    old_brief = "Implement the previously accepted Prototype."
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=old_brief,
    )
    session = service.get_session("scenario", "recipes")
    session["status"] = "failed"
    session["last_execution_brief"] = old_brief
    session["prototype_acceptance"] = {"digest": "sha256:new-acceptance"}
    session["last_failure"] = {
        "stage": "development_feedback",
        "failure_class": "capability_blocked",
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda _self, value: dict(value),
    )

    instruction = "Implement the newly accepted Prototype revision."
    followed = service.submit_turn(
        text=instruction,
        object_type="scenario",
        object_id="recipes",
    )

    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )
    request = task["realize_request"]
    assert request["artifacts"]["implementation_brief"] == instruction
    assert old_brief not in request["acceptance"]["checks"]


def test_session_read_uses_atomic_snapshot_without_waiting_for_writer_lock(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from adaos.services.artifact_pipeline.storage import (
        atomic_write_json,
        mutation_lock,
    )

    service = _service(tmp_path)
    path = service._session_path("scenario", "recipes")
    started = Event()
    session = {
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "status": "failed",
    }
    atomic_write_json(path, session)

    def read():
        started.set()
        return service.get_session("scenario", "recipes")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with mutation_lock(service.root / ".mutation.lock"):
            pending = pool.submit(read)
            assert started.wait(5)
            assert pending.result(timeout=5)["session_id"] == session["session_id"]


def test_retry_failed_reuses_governed_request_and_refreshes_prototype_acceptance(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "status": "failed",
        "prototype_acceptance": {"acceptance_id": "old"},
        "implementation_brief": "Implement the accepted recipe prototype.",
        "current_task_id": "task.failed",
        "updated_at": "2026-09-04T00:00:00+00:00",
    }
    service._save_session(session)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "realize_request": {
                "artifacts": {
                    "implementation_brief": "Implement the exact failed follow-up."
                }
            }
        }
    )
    refreshed_acceptance = {"acceptance_id": "current", "decision": "accepted"}
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_args: {"active_phase": "prototype"},
            require_current_prototype_acceptance=lambda *_args: refreshed_acceptance
        ),
    )
    submitted: list[dict] = []

    def _submit_turn(**kwargs):
        submitted.append(dict(kwargs))
        return {"ok": True, "session": {"status": "queued"}}

    monkeypatch.setattr(
        BuilderAutomationService,
        "submit_turn",
        lambda self, **kwargs: _submit_turn(**kwargs),
    )

    result = service.retry_failed(
        object_type="scenario",
        object_id="recipes",
        webspace_id="desktop-dev",
        agent_profile={
            "provider": "openai-codex-cli",
            "model": "gpt-5.5",
            "reasoning_effort": "high",
        },
    )

    assert result["retried_unchanged_request"] is True
    assert submitted[0]["text"] == (
        "Retry the unchanged accepted implementation after the previous "
        "executor failure. Do not reinterpret or expand the user request."
    )
    assert submitted[0]["agent_profile"] == {
        "provider": "openai-codex-cli",
        "model": "gpt-5.5",
        "reasoning_effort": "high",
    }
    assert service.get_session("scenario", "recipes")["prototype_acceptance"] == (
        refreshed_acceptance
    )
    assert service.get_session("scenario", "recipes")["last_execution_brief"] == (
        "Implement the exact failed follow-up."
    )


@pytest.mark.parametrize(
    "expected_id,iteration",
    [
        ("other", 2),
        ("automation.scenario.recipes", 1),
        (None, 2),
        ("automation.scenario.recipes", True),
    ],
)
def test_followup_rejects_stale_or_partial_iteration_preconditions(
    tmp_path, monkeypatch, expected_id, iteration
):
    service = _service(tmp_path)
    service._save_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "failed",
            "iteration": 2,
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda *a, **kw: pytest.fail("must not submit"),
    )
    with pytest.raises(ValueError, match="expected session iteration"):
        service.submit_turn(
            text="Correction",
            object_type="scenario",
            object_id="recipes",
            expected_session_id=expected_id,
            expected_iteration=iteration,
        )
    assert service.get_session("scenario", "recipes")["iteration"] == 2


def test_retry_failed_stops_before_codex_when_prototype_acceptance_is_stale(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "failed",
            "prototype_acceptance": {"acceptance_id": "old"},
            "updated_at": "2026-09-04T00:00:00+00:00",
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )

    def _stale(*_args):
        raise ValueError("prototype acceptance is stale: prototype_resources")

    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_args: {"active_phase": "prototype"},
            require_current_prototype_acceptance=_stale,
        ),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "submit_turn",
        lambda self, **_kwargs: pytest.fail("Codex must not be submitted"),
    )

    with pytest.raises(ValueError, match="prototype acceptance is stale"):
        service.retry_failed(object_type="scenario", object_id="recipes")


def test_retry_failed_automation_iteration_reuses_immutable_acceptance(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "failed",
            "iteration": 2,
            "prototype_acceptance": {"acceptance_id": "accepted.prototype"},
            "updated_at": "2026-09-04T00:00:00+00:00",
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_args: {"active_phase": "automation"},
            require_current_prototype_acceptance=lambda *_args: pytest.fail(
                "Automation source must not be re-admitted as a Prototype"
            ),
        ),
    )
    submitted: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "submit_turn",
        lambda self, **kwargs: submitted.append(dict(kwargs))
        or {"ok": True, "session": {"status": "queued"}},
    )

    result = service.retry_failed(object_type="scenario", object_id="recipes")

    assert result["retried_unchanged_request"] is True
    assert submitted[0]["text"] == _UNCHANGED_RETRY_INSTRUCTION
    assert service.get_session("scenario", "recipes")["prototype_acceptance"] == {
        "acceptance_id": "accepted.prototype"
    }


@pytest.mark.parametrize("replace_profile", [False, True])
def test_retry_after_reaccepting_same_change_reenters_automation(
    tmp_path: Path,
    monkeypatch,
    replace_profile: bool,
) -> None:
    service = _service(tmp_path)
    old_profile = {"model": "gpt-5.4", "reasoning_effort": "medium"}
    new_profile = {"model": "gpt-5.5", "reasoning_effort": "medium"}
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "failed",
            "iteration": 1,
            "change_set_id": "change.recipes",
            "change_id": "automation.failed",
            "current_task_id": "task.failed",
            "agent_profile": old_profile,
            "finalization_started_at": "2026-09-04T00:00:00+00:00",
            "updated_at": "2026-09-04T00:00:00+00:00",
        }
    )
    transitions: list[str] = []
    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "prototype",
            "governed": {"state": "automation_ready"},
            "change_set": {
                "change_set_id": "change.recipes",
                "status": "approved",
                "gate": "automation",
            },
        },
        transition=lambda *_args, **_kwargs: transitions.append(_args[2]) or {},
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_refresh_session_companion_skill_ids",
        lambda self, session: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_capture_preview_binding",
        lambda self, session: None,
    )
    submissions: list[dict] = []

    def _submit(_self, _session, **kwargs):
        submissions.append(dict(kwargs))
        return {"task": {"task_id": "task.retry"}}

    monkeypatch.setattr(BuilderAutomationService, "_submit", _submit)
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_started_session",
        lambda self, session: session,
    )
    monkeypatch.setattr(BuilderAutomationService, "_launch_worker", lambda *_args: None)

    result = service.submit_turn(
        text=_UNCHANGED_RETRY_INSTRUCTION,
        object_type="scenario",
        object_id="recipes",
        agent_profile=new_profile if replace_profile else None,
    )

    assert result["status"] == "automation_queued"
    assert submissions[0]["canonical_change_authority"] is True
    assert transitions == ["automation_started"]
    retained = service.get_session("scenario", "recipes")
    assert retained["iteration"] == 2
    assert "finalization_started_at" not in retained
    expected_profile = (
        {**new_profile, "provider": "openai-codex-cli"}
        if replace_profile
        else old_profile
    )
    assert retained["agent_profile"] == expected_profile
    history = retained.get("agent_profile_history") or []
    assert len(history) == int(replace_profile)
    if replace_profile:
        assert history[0]["iteration"] == 1
        assert history[0]["task_id"] == "task.failed"
        assert history[0]["profile"] == old_profile
        assert history[0]["replaced_at"]


def test_browser_feedback_repair_keeps_canonical_change_authority(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "failed",
            "iteration": 2,
            "change_set_id": "change.recipes",
            "change_id": "automation.browser-feedback",
            "current_task_id": "task.browser-feedback-source",
            "pending_browser_feedback": {"status": "failed"},
            "updated_at": "2026-09-04T00:00:00+00:00",
        }
    )
    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "automation",
            "governed": {"state": "automation_waiting"},
            "change_set": {
                "change_set_id": "change.recipes",
                "status": "approved",
                "gate": "automation",
            },
        },
        transition=lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_qualified_continuation_checkpoint",
        lambda self, session: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_refresh_session_companion_skill_ids",
        lambda self, session: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_capture_preview_binding",
        lambda self, session: None,
    )
    submissions: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda _self, _session, **kwargs: submissions.append(dict(kwargs))
        or {"task": {"task_id": "task.browser-feedback-repair"}},
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_started_session",
        lambda self, session: session,
    )
    monkeypatch.setattr(BuilderAutomationService, "_launch_worker", lambda *_args: None)

    result = service.submit_turn(
        text="Repair only the independently observed browser failures.",
        object_type="scenario",
        object_id="recipes",
    )

    assert result["status"] == "automation_queued"
    assert submissions[0]["canonical_change_authority"] is True


def test_followup_in_automation_phase_uses_iteration_without_reacceptance(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "failed",
            "iteration": 1,
            "change_set_id": "change.recipes",
            "current_task_id": "task.failed",
            "updated_at": "2026-09-04T00:00:00+00:00",
        }
    )
    transitions: list[str] = []
    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "automation",
            "governed": {"state": "automation_ready"},
            "automation": {"status": "failed", "head_task_id": "task.failed"},
            "change_set": {
                "change_set_id": "change.recipes",
                "status": "blocked",
                "gate": "automation",
            },
        },
        require_current_prototype_acceptance=lambda *_args: pytest.fail(
            "an Automation iteration must reuse its immutable Prototype receipt"
        ),
        transition=lambda *_args, **_kwargs: transitions.append(_args[2]) or {},
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_refresh_session_companion_skill_ids",
        lambda self, session: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_capture_preview_binding", lambda self, session: None
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda self, session, **_kwargs: {"task": {"task_id": "task.followup"}},
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_notify_started_session", lambda self, session: session
    )
    monkeypatch.setattr(BuilderAutomationService, "_launch_worker", lambda *_args: None)

    result = service.submit_turn(
        text="Repair the accepted implementation wiring.",
        object_type="scenario",
        object_id="recipes",
    )

    assert result["status"] == "automation_queued"
    assert transitions == ["automation_iteration_started"]
    assert service.get_session("scenario", "recipes")["iteration"] == 2


def test_execute_keeps_the_reviewed_prototype_binding(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    workflow = SimpleNamespace(
        describe=lambda *_args: {"prototype": {"acceptance_required": True}},
        require_current_prototype_acceptance=lambda *_args: {"digest": "sha256:" + "a" * 64},
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(BuilderAutomationService, "_submit", lambda *_args, **_kw: pytest.fail("stale approval submitted"))
    with pytest.raises(ValueError, match="Prototype approval changed"):
        service.start_from_execute(
            object_type="scenario", object_id="recipes", implementation_brief="Implement the reviewed menu.",
            expected_prototype_acceptance_digest="sha256:" + "b" * 64,
        )
    assert service.get_session("scenario", "recipes") is None


def test_initial_automation_preflights_acceptance_before_session_mutation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    original = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "status": "failed",
        "iteration": 1,
        "change_set_id": "change.recipes",
        "current_task_id": "task.failed",
        "updated_at": "2026-09-04T00:00:00+00:00",
    }
    service._save_session(original)

    def reject_acceptance(*_args):
        raise ValueError("Prototype acceptance is stale")

    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "prototype",
            "governed": {"state": "automation_ready"},
            "prototype": {"acceptance_required": True},
            "change_set": {
                "change_set_id": "change.recipes",
                "status": "approved",
                "gate": "automation",
            },
        },
        require_current_prototype_acceptance=reject_acceptance,
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda *_args, **_kwargs: pytest.fail("task must not be created"),
    )

    with pytest.raises(ValueError, match="acceptance is stale"):
        service.submit_turn(
            text="Start the accepted implementation.",
            object_type="scenario",
            object_id="recipes",
        )

    retained = service.get_session("scenario", "recipes")
    assert retained["iteration"] == original["iteration"]
    assert retained["current_task_id"] == original["current_task_id"]
    assert retained.get("turns") is None


def test_retry_replays_its_queued_task_without_creating_a_duplicate(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "status": "queued",
        "iteration": 2,
        "change_id": "automation.retry",
        "current_task_id": "task.retry",
        "turns": [{"iteration": 2, "text": _UNCHANGED_RETRY_INSTRUCTION}],
        "updated_at": "2026-09-04T00:00:00+00:00",
    }
    service._save_session(session)
    transitions: list[str] = []
    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "prototype",
            "governed": {"state": "automation_ready"},
        },
        require_current_prototype_acceptance=lambda *_args: {
            "acceptance_id": "acceptance.current"
        },
        transition=lambda *_args, **_kwargs: transitions.append(_args[2]) or {},
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    service.factory = SimpleNamespace(
        read_task=lambda task_id: {"task_id": task_id, "status": "queued"}
    )
    launched: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_launch_worker",
        lambda self, session_id: launched.append(session_id),
    )

    result = service.retry_failed(object_type="scenario", object_id="recipes")

    assert result["recovered_queued_retry"] is True
    assert result["task"]["task_id"] == "task.retry"
    assert transitions == ["automation_started"]
    assert launched == ["automation.scenario.recipes"]


def test_retry_replays_queued_browser_feedback_repair_after_worker_restart(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    instruction = "Repair only the independently observed browser failures below."
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "status": "queued",
        "iteration": 3,
        "change_id": "automation.browser-repair",
        "current_task_id": "task.browser-repair",
        "last_execution_brief": instruction,
        "pending_browser_feedback": {"status": "failed"},
        "turns": [{"iteration": 3, "text": instruction}],
        "updated_at": "2026-09-04T00:00:00+00:00",
    }
    service._save_session(session)
    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "automation",
            "governed": {"state": "automation_waiting"},
            "automation": {
                "status": "in_progress",
                "head_task_id": "task.browser-repair",
            },
        }
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    service.factory = SimpleNamespace(
        read_task=lambda task_id: {"task_id": task_id, "status": "queued"}
    )
    launched: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_launch_worker",
        lambda self, session_id: launched.append(session_id),
    )

    result = service.retry_failed(object_type="scenario", object_id="recipes")

    assert result["recovered_queued_retry"] is True
    assert result["recovered_browser_feedback_repair"] is True
    assert result["task"]["task_id"] == "task.browser-repair"
    assert launched == ["automation.scenario.recipes"]


def test_retry_recovers_queued_followup_created_before_workflow_transition(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "queued",
            "iteration": 3,
            "change_id": "automation.followup",
            "current_task_id": "task.followup",
            "task_history": ["task.failed", "task.followup"],
            "turns": [
                {
                    "iteration": 3,
                    "text": "Reconcile the already applied wiring correction.",
                }
            ],
            "updated_at": "2026-09-04T00:00:00+00:00",
        }
    )
    transitions: list[tuple[str, dict]] = []
    workflow = SimpleNamespace(
        describe=lambda *_args: {
            "active_phase": "automation",
            "governed": {"state": "automation_ready"},
            "automation": {"status": "failed", "head_task_id": "task.failed"},
        },
        transition=lambda *_args, **kwargs: transitions.append(
            (_args[2], dict(kwargs.get("metadata") or {}))
        )
        or {},
    )
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: workflow)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    service.factory = SimpleNamespace(
        read_task=lambda task_id: {"task_id": task_id, "status": "queued"}
    )
    launched: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_launch_worker",
        lambda self, session_id: launched.append(session_id),
    )

    result = service.retry_failed(object_type="scenario", object_id="recipes")

    assert result["recovered_queued_submission"] is True
    assert transitions[0][0] == "automation_iteration_started"
    assert transitions[0][1]["reconciliation"] is True
    assert transitions[0][1]["task_id"] == "task.followup"
    assert launched == ["automation.scenario.recipes"]


def test_background_automation_launches_durable_worker_process(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.repo_root = tmp_path / 'older-control-checkout'
    service.repo_root.mkdir()
    service.background = True
    monkeypatch.delenv("ADAOS_BUILDER_AUTOMATION_RESOURCE_PRIORITY", raising=False)
    launched: list[tuple[list[str], dict]] = []
    worker_root = (
        service.state_dir
        / "builder"
        / "automation_workers"
        / "automation.scenario.recipes"
    )

    def _popen(command, **kwargs):
        launched.append((list(command), dict(kwargs)))
        worker_root.mkdir(parents=True, exist_ok=True)
        (worker_root / "ready.json").write_text(
            json.dumps(
                {
                    "schema": "adaos.builder.automation_worker_ready.v1",
                    "session_id": "automation.scenario.recipes",
                    "core_identity": json.loads(kwargs['env']['ADAOS_BUILDER_WORKER_CORE_IDENTITY']),
                    "status": "ready",
                    "pid": 4243,
                    "ready_at": "2026-08-20T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(pid=4242, poll=lambda: None)

    monkeypatch.setattr(automation_module.subprocess, "Popen", _popen)

    result = service._launch_worker_process("automation.scenario.recipes")

    assert result["pid"] == 4242
    assert result["status"] == "ready"
    assert result["worker_pid"] == 4243
    assert result["repo_root"] == str(service.repo_root.resolve())
    assert result["executable"]
    assert launched[0][0][-2:] == ["--session-id", "automation.scenario.recipes"]
    assert launched[0][1]["env"]["ADAOS_BASE_DIR"] == str(
        service.state_dir.parent.resolve()
    )
    launch = json.loads(
        (
            service.state_dir
            / "builder"
            / "automation_workers"
            / "automation.scenario.recipes"
            / "launch.json"
        ).read_text(encoding="utf-8")
    )
    assert launch["session_id"] == "automation.scenario.recipes"
    assert launch["status"] == "ready"
    assert launch["resource_policy"]["mode"] == "background"
    assert launch["resource_policy"]["inherited_by_children"] is True
    from adaos.services.builder.worker_identity import worker_core_identity
    assert launch['core_identity'] == worker_core_identity()
    assert launched[0][1]['env']['PYTHONPATH'].split(automation_module.os.pathsep)[0] == worker_core_identity()['source_root']
    assert launch['core_identity']['source_root'] != str(service.repo_root / 'src')
    if automation_module.os.name == "nt":
        breakaway = getattr(
            automation_module.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0
        )
        if breakaway:
            assert launched[0][1]["creationflags"] & breakaway
            assert launch["resource_policy"]["job_breakaway"] is True


def test_canonical_worker_session_lookup_reads_only_its_record(tmp_path: Path, monkeypatch):
    service = _service(tmp_path)
    identity = "automation.scenario.recipes.edition"
    path = service._session_path("scenario", "recipes.edition")
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"session_id": identity, "object_type": "scenario", "object_id": "recipes.edition"}
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(BuilderAutomationService, "_hydrate_session_compatibility", lambda self, value: dict(value))

    def reject_scan(*args, **kwargs):
        pytest.fail("The addressed worker must not scan other sessions")

    with monkeypatch.context() as addressed:
        addressed.setattr(Path, "glob", reject_scan)
        assert service._find_session_by_id(identity) == record
        assert service._find_session_by_id("automation.scenario.unknown") is None
        path.write_text(json.dumps({**record, "session_id": "automation.scenario.other"}), encoding="utf-8")
        assert service._find_session_by_id(identity) is None


def test_legacy_worker_session_identity_retains_lookup_compatibility(tmp_path: Path, monkeypatch):
    service = _service(tmp_path)
    path = service._session_path("skill", "demo")
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"session_id": "legacy-session", "object_type": "skill", "object_id": "demo"}
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(BuilderAutomationService, "_hydrate_session_compatibility", lambda self, value: dict(value))

    assert service._find_session_by_id("legacy-session") == record


def test_background_automation_accepts_booting_handshake(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.background = True
    worker_root = (
        service.state_dir
        / "builder"
        / "automation_workers"
        / "automation.skill.booting"
    )

    def _popen(command, **kwargs):
        worker_root.mkdir(parents=True, exist_ok=True)
        (worker_root / "ready.json").write_text(
            json.dumps(
                {
                    "schema": "adaos.builder.automation_worker_ready.v1",
                    "session_id": "automation.skill.booting",
                    "core_identity": json.loads(kwargs['env']['ADAOS_BUILDER_WORKER_CORE_IDENTITY']),
                    "status": "booting",
                    "pid": 5253,
                    "recorded_at": "2026-09-03T00:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(pid=5252, poll=lambda: None)

    monkeypatch.setattr(automation_module.subprocess, "Popen", _popen)

    result = service._launch_worker_process("automation.skill.booting")

    assert result["status"] == "booting"
    assert result["worker_pid"] == 5253
    assert result["booting_at"] == "2026-09-03T00:00:00+00:00"


def test_background_automation_does_not_relaunch_active_worker(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.background = True
    monkeypatch.setattr(
        BuilderAutomationService,
        "_detached_worker_is_active",
        lambda _self, _session_id: True,
    )
    launches: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_launch_worker_process",
        lambda _self, session_id: launches.append(session_id),
    )

    service._launch_worker("automation.skill.active")

    assert launches == []


def test_background_automation_rejects_worker_without_ready_handshake(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.background = True

    monkeypatch.setattr(
        automation_module.subprocess,
        "Popen",
        lambda *_args, **_kwargs: SimpleNamespace(pid=4242, poll=lambda: 7),
    )

    with pytest.raises(RuntimeError, match="exited before readiness handshake"):
        service._launch_worker_process("automation.skill.failed")

    launch = json.loads(
        (
            service.state_dir
            / "builder"
            / "automation_workers"
            / "automation.skill.failed"
            / "launch.json"
        ).read_text(encoding="utf-8")
    )
    assert launch["status"] == "failed"
    assert "code 7" in launch["error"]


def test_automation_worker_uses_background_priority_on_windows(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_BUILDER_AUTOMATION_RESOURCE_PRIORITY", raising=False)
    monkeypatch.setattr(
        automation_module.subprocess,
        "BELOW_NORMAL_PRIORITY_CLASS",
        0x4000,
        raising=False,
    )

    command, creationflags, policy = (
        automation_module._automation_worker_resource_policy(
            ["python", "-m", "worker"],
            platform_name="nt",
        )
    )

    assert command == ["python", "-m", "worker"]
    assert creationflags & 0x4000
    assert policy["cpu_priority"] == "below_normal"
    assert policy["inherited_by_children"] is True


def test_automation_worker_uses_nice_and_idle_io_on_linux(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_BUILDER_AUTOMATION_RESOURCE_PRIORITY", raising=False)
    monkeypatch.setattr(
        automation_module.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"nice", "ionice"} else None,
    )

    command, creationflags, policy = (
        automation_module._automation_worker_resource_policy(
            ["python", "-m", "worker"],
            platform_name="posix",
        )
    )

    assert command == [
        "/usr/bin/ionice",
        "-c",
        "3",
        "/usr/bin/nice",
        "-n",
        "10",
        "python",
        "-m",
        "worker",
    ]
    assert creationflags == 0
    assert policy["cpu_priority"] == "nice:10"
    assert policy["io_priority"] == "idle"


def test_automation_rejects_unvalidated_prototype_handoff_before_mutation(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    with pytest.raises(ValueError, match="invalid prototype handoff"):
        service.start_from_execute(
            object_type="scenario",
            object_id="recipes",
            implementation_brief="Implement the executable prototype requirements.",
            prototype_handoff={"schema": "adaos.builder.prototype_handoff.v1"},
        )
    assert service.get_session("scenario", "recipes") is None


def test_automation_worker_executes_its_submitted_task_not_an_older_queue_item(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    older = service.factory.submit_realize_request(
        {
            "request_id": "realize.test.older-builder-task",
            "target": {"type": "scenario", "id": "older_scenario"},
        }
    )["task"]

    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the approved recipe prototype.",
        webspace_id="prompt-dev",
        conversation_id="conv.builder.recipes",
    )

    status = service.status(object_type="scenario", object_id="recipes")
    assert status["session"]["status"] == "completed"
    submitted_task_id = status["session"]["current_task_id"]
    tasks = {
        item["task_id"]: item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
    }
    assert tasks[older["task_id"]]["status"] == "queued"
    assert tasks[submitted_task_id]["status"] == "completed"


def test_automation_carries_active_change_set_into_isolated_codex_request(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": "CS-recipes-store-sync",
            "request": "Synchronize shopping items with the store API.",
            "issues": [
                {
                    "issue_id": "store-sync",
                    "title": "Implement transactional store synchronization",
                    "lane": "automation",
                    "acceptance_criteria": [
                        "A failed remote request leaves the local shopping list unchanged."
                    ],
                }
            ],
        },
    )

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the approved store synchronization change set.",
        webspace_id="prompt-dev",
        conversation_id="conv.builder.recipes",
    )

    assert started["session"]["change_set_id"] == "CS-recipes-store-sync"
    assert started["automation"]["change_set_id"] == "CS-recipes-store-sync"
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )
    request = task["realize_request"]
    assert request["links"]["change_set_id"] == "CS-recipes-store-sync"
    assert request["links"]["canonical_change_id"] == "CS-recipes-store-sync"
    assert request["links"]["context_packet_digest"].startswith("sha256:")
    assert request["artifacts"]["change_set"]["issues"][0]["issue_id"] == "store-sync"
    packet = _realize_content_artifact(service, task, "context_packet")
    assert packet["schema"] == "adaos.builder.context_packet.v1"
    assert packet["digest"] == request["links"]["context_packet_digest"]
    assert packet["change"]["change_id"] == "CS-recipes-store-sync"
    assert packet["facets"]["execution_authority"]["phase"] == "automation"
    assert packet["facets"]["execution_authority"]["observed_phase"] == "prototype"
    assert packet["facets"]["data_policy"]["execution_mode"] == "implemented_resources"
    assert (
        packet["facets"]["data_policy"]["local_release_lifecycle"]["manifest_field"]
        == "skill.yaml:data_lifecycle"
    )
    assert started["session"]["canonical_change_id"] == "CS-recipes-store-sync"
    assert started["session"]["context_packet_digest"] == packet["digest"]
    serialized_packet = json.dumps(packet, ensure_ascii=False).lower()
    assert "raw_transcript" not in serialized_packet
    assert (
        "A failed remote request leaves the local shopping list unchanged."
        in request["acceptance"]["checks"]
    )
    workflow = service._workflow().describe("scenario", "recipes")
    assert (
        started["session"]["change_id"] in workflow["change_set"]["member_change_ids"]
    )
    automation_run = next(
        item
        for item in workflow["change"]["runs"]
        if item["run_id"] == started["session"]["current_task_id"]
    )
    assert automation_run["context_packet_digest"] == packet["digest"]
    assert automation_run["status"] == "running"
    assert automation_run["activity"] == "automation_started"


def test_automation_rejects_change_set_before_prototype_approval(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": "CS-recipes-layout",
            "request": "Add a favorites section.",
            "issues": [
                {
                    "issue_id": "favorites-layout",
                    "title": "Add a favorites section",
                    "lane": "prototype",
                    "acceptance_criteria": ["Favorites is visible in the navigation."],
                }
            ],
        },
    )

    with pytest.raises(ValueError, match="Prototype revision must be accepted"):
        service.start_from_execute(
            object_type="scenario",
            object_id="recipes",
            implementation_brief="Implement favorites.",
            webspace_id="prompt-dev",
        )


def test_dev_ticket_followup_extends_active_trial_batch(tmp_path: Path) -> None:
    service = _service(tmp_path)
    workflow = service._workflow()
    workflow.transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": "CS-recipes-trial",
            "request": "Implement the first accepted repair.",
            "issues": [
                {
                    "issue_id": "first-repair",
                    "title": "Implement the first accepted repair",
                    "lane": "automation",
                    "acceptance_criteria": ["The first repair works."],
                }
            ],
        },
    )
    workflow.transition(
        "scenario",
        "recipes",
        "automation_started",
        metadata={"confirmed": True, "task_id": "task.first", "run_id": "task.first"},
    )
    workflow.transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"confirmed": True, "task_id": "task.first", "version": "0.1.1"},
    )
    workflow.transition(
        "scenario",
        "recipes",
        "checkpoint_recorded",
        metadata={
            "confirmed": True,
            "change_id": "checkpoint-first",
            "package_digest": "sha256:" + "1" * 64,
            "source_revision": "a" * 40,
        },
    )

    followup_brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "summary": "Rename the visible metrics heading.",
            "repair_hints": {"profile": "surgical_ui"},
            "context": "x" * 5000,
        }
    )
    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=followup_brief,
        webspace_id="prompt-dev",
        links={"development_ticket_id": "dticket.followup"},
    )

    assert started["session"]["change_set_id"] == "CS-recipes-trial"
    projected = workflow.describe("scenario", "recipes")
    followup = next(
        item
        for item in projected["change_set"]["issues"]
        if item["issue_id"] == "automation-followup-dticket.followup"
    )
    assert followup["lane"] == "automation"
    assert followup["source_message_ids"] == ["dticket.followup"]
    assert started["session"]["links"]["development_ticket_ids"] == ["dticket.followup"]
    assert "dticket.followup" in projected["change_set"]["source_message_ids"]
    assert projected["change_set"]["request_addenda"][-1] == (
        "Rename the visible metrics heading."
    )
    assert started["session"]["current_task_id"] != "task.first"
    task = service.factory.read_task(started["session"]["current_task_id"])
    task_checks = task["realize_request"]["acceptance"]["checks"]
    assert any("Rename the visible metrics heading" in item for item in task_checks)
    assert not any("first repair works" in item.lower() for item in task_checks)
    execution_change = task["realize_request"]["artifacts"]["change_set"]
    assert [item["issue_id"] for item in execution_change["issues"]] == [
        "automation-followup-dticket.followup"
    ]


def test_followup_recovers_stale_trial_preparation_without_candidate(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the first accepted repair.",
        webspace_id="prompt-dev",
    )
    session = service.status(object_type="scenario", object_id="recipes")["session"]
    assert session["status"] == "completed"
    workflow = service._workflow()
    workflow.transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"task_id": session["current_task_id"], "version": "0.1.1"},
    )
    workflow.transition(
        "scenario",
        "recipes",
        "checkpoint_recorded",
        metadata={
            "confirmed": True,
            "change_id": session["change_id"],
            "package_digest": "sha256:" + "1" * 64,
            "source_revision": "a" * 40,
        },
    )
    before = workflow.describe("scenario", "recipes")
    assert before["governed"]["state"] == "trial_ready"
    workflow.transition(
        "scenario",
        "recipes",
        "candidate_preparation_started",
        metadata={
            "confirmed": True,
            "activity_attempt_id": "trial-attempt.interrupted",
            "idempotency_key": "trial-attempt.interrupted",
        },
    )
    state_path = workflow._state_path("scenario", "recipes")
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    persisted["workflow"]["delivery"]["activation_started_at"] = (
        "2000-01-01T00:00:00+00:00"
    )
    state_path.write_text(json.dumps(persisted), encoding="utf-8")

    result = service.start_followup_dev_ticket_repair(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Rename the selected metric heading.",
        links={"development_ticket_id": "dticket.followup"},
        webspace_id="prompt-dev",
    )

    projected = workflow.describe("scenario", "recipes")
    actions = [item["action"] for item in projected["history"]]
    assert result["followup_dev_ticket_repair"] is True
    assert "candidate_preparation_unknown" in actions
    assert "change_issues_added" in actions
    assert any(
        item["issue_id"] == "automation-followup-dticket.followup"
        for item in projected["change_set"]["issues"]
    )


@pytest.mark.parametrize("entrypoint", ["followup", "execute"])
def test_followup_rolls_full_trial_batch_into_successor_change(
    tmp_path: Path,
    entrypoint: str,
) -> None:
    service = _service(tmp_path)
    workflow = service._workflow()
    predecessor_id = "CS-recipes-full-trial"
    workflow.transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": predecessor_id,
            "request": "Implement the accepted repair batch.",
            "issues": [
                {
                    "issue_id": "i0",
                    "title": "Repair",
                    "lane": "automation",
                    "acceptance_criteria": ["Works."],
                }
            ],
        },
    )
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the accepted repair batch.",
        webspace_id="prompt-dev",
    )
    session = service.status(object_type="scenario", object_id="recipes")["session"]
    assert session["status"] == "completed"
    workflow.transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={
            "confirmed": True,
            "task_id": session["current_task_id"],
            "version": "0.1.1",
        },
    )
    workflow.transition(
        "scenario",
        "recipes",
        "checkpoint_recorded",
        metadata={
            "confirmed": True,
            "change_id": session["change_id"],
            "package_digest": "sha256:" + "1" * 64,
            "source_revision": "a" * 40,
        },
    )
    # Historical batches can reach the cap over many accepted iterations. Keep
    # this fixture focused on rollover without replaying 49 paid model turns.
    state_path = workflow._state_path("scenario", "recipes")
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    accepted = persisted["workflow"]["change"]["issues"][0]
    full_batch = [
        {
            **accepted,
            "issue_id": f"i{index}",
            "status": "resolved",
        }
        for index in range(50)
    ]
    persisted["workflow"]["change"]["issues"] = full_batch
    state_path.write_text(json.dumps(persisted), encoding="utf-8")

    links = {
        "development_ticket_id": "dticket.projects",
        "development_ticket_ids": [
            "dticket.projects",
            "dticket.publication",
        ],
        "builder_repair_id": "repair.successor",
    }
    if entrypoint == "followup":
        result = service.start_followup_dev_ticket_repair(
            object_type="scenario",
            object_id="recipes",
            implementation_brief="Add project selection and publication planning.",
            links=links,
            webspace_id="prompt-dev",
        )
    else:
        result = service.start_from_execute(
            object_type="scenario",
            object_id="recipes",
            implementation_brief="Add project selection and publication planning.",
            links=links,
            webspace_id="prompt-dev",
        )

    projected = workflow.describe("scenario", "recipes")
    successor = projected["change_set"]
    if entrypoint == "followup":
        assert result["followup_dev_ticket_repair"] is True
    assert successor["change_set_id"].startswith("CH-followup-")
    assert successor["change_set_id"] != predecessor_id
    assert successor["supersedes_change_set_id"] == predecessor_id
    assert {item["issue_id"] for item in successor["issues"]} == {
        "automation-followup-dticket.projects",
        "automation-followup-dticket.publication",
    }
    assert len(projected["change_portfolio"][predecessor_id]["change"]["issues"]) == 50
    assert result["session"]["change_set_id"] == successor["change_set_id"]
    assert predecessor_id in result["session"]["change_set_history"]


def test_followup_does_not_interrupt_active_trial_preparation(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the first accepted repair.",
        webspace_id="prompt-dev",
    )
    session = service.status(object_type="scenario", object_id="recipes")["session"]
    assert session["status"] == "completed"
    workflow = service._workflow()
    workflow.transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"task_id": session["current_task_id"], "version": "0.1.1"},
    )
    workflow.transition(
        "scenario",
        "recipes",
        "checkpoint_recorded",
        metadata={
            "confirmed": True,
            "change_id": session["change_id"],
            "package_digest": "sha256:" + "1" * 64,
            "source_revision": "a" * 40,
        },
    )
    workflow.transition(
        "scenario",
        "recipes",
        "candidate_preparation_started",
        metadata={
            "confirmed": True,
            "activity_attempt_id": "trial-attempt.active",
            "idempotency_key": "trial-attempt.active",
        },
    )

    with pytest.raises(ValueError, match="waiting for active Trial preparation"):
        service.start_followup_dev_ticket_repair(
            object_type="scenario",
            object_id="recipes",
            implementation_brief="Rename the selected metric heading.",
            links={"development_ticket_id": "dticket.followup"},
            webspace_id="prompt-dev",
        )

    projected = workflow.describe("scenario", "recipes")
    assert projected["governed"]["state"] == "trial_waiting"
    assert not any(
        item["issue_id"] == "automation-followup-dticket.followup"
        for item in projected["change_set"]["issues"]
    )


def test_reopened_dev_ticket_adds_a_revision_to_active_trial_batch(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    workflow = service._workflow()
    workflow.transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": "CS-recipes-trial",
            "request": "Implement the accepted repair.",
            "issues": [
                {
                    "issue_id": "automation-followup-dticket.followup",
                    "title": "Implement the accepted repair",
                    "lane": "automation",
                    "status": "resolved",
                    "acceptance_criteria": ["The accepted repair works."],
                }
            ],
        },
    )
    workflow.transition(
        "scenario",
        "recipes",
        "automation_started",
        metadata={"confirmed": True, "task_id": "task.first", "run_id": "task.first"},
    )
    workflow.transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"confirmed": True, "task_id": "task.first", "version": "0.1.1"},
    )
    workflow.transition(
        "scenario",
        "recipes",
        "checkpoint_recorded",
        metadata={
            "confirmed": True,
            "change_id": "checkpoint-first",
            "package_digest": "sha256:" + "1" * 64,
            "source_revision": "a" * 40,
        },
    )

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=json.dumps(
            {
                "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "summary": "Correct the semantic CRUD views.",
                "repair_hints": {"profile": "resource_crud"},
            }
        ),
        webspace_id="prompt-dev",
        links={
            "development_ticket_id": "dticket.followup",
            "builder_repair_id": "repair.second",
        },
    )

    projected = workflow.describe("scenario", "recipes")
    revisions = [
        item
        for item in projected["change_set"]["issues"]
        if str(item["issue_id"]).startswith("automation-followup-dticket.followup")
    ]
    assert len(revisions) == 2
    assert revisions[-1]["issue_id"] != "automation-followup-dticket.followup"
    assert revisions[-1]["status"] == "open"
    assert projected["change_set"]["gate"] == "automation"
    assert started["session"]["current_task_id"] != "task.first"


def test_scenario_automation_uses_project_owned_skill_as_companion(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    _write_project_manifest(
        service.dev_scenarios_root.parent,
        skill_ids=("recipes_control_skill",),
    )

    companions = service._resolve_companion_skill_ids("scenario", "recipes")

    assert companions == ["recipes_control_skill"]


def test_scenario_automation_materializes_installed_cbs_delivery_as_shared_dependency(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from adaos.domain.capability_binding_state import (
        BindingDefinition,
        BindingDelivery,
        CapabilityContract,
    )
    from adaos.services.capability_binding_state import PortableContractCatalog
    from adaos.sdk.developer import compositions

    service = _service(tmp_path)
    provider_id = "gmail_shared_provider"
    provider_root = service.dev_skills_root / provider_id
    provider_root.mkdir(parents=True)
    (provider_root / "skill.yaml").write_text(
        f"name: {provider_id}\nversion: 1.2.3\n", encoding="utf-8"
    )
    capability = CapabilityContract.create(
        capability_ref="capability:mail.messages.manage",
        version="1.0.0",
        title="Manage messages",
        operations=(
            {
                "operation_id": "list_messages",
                "input_schema": {"type": "object"},
                "output_schema": {"type": "object"},
                "errors": ["provider_unavailable"],
            },
        ),
    )
    binding = BindingDefinition.create(
        binding_definition_ref="binding-definition:mail.messages.manage.google-gmail",
        version="1.0.0",
        capability_ref=capability.capability_ref,
        capability_version=capability.version,
        entry_protocol="adaos.skill.tools.v1",
        implementation_entrypoint="mail.messages.manage.google-gmail",
        state_support=(),
        modes=("production",),
        environment_constraints={
            "profile_classes": ["local"],
            "provider_features": ["gmail_modify"],
        },
        authority_requirements=("providers.google.gmail",),
        conformance_obligations=("capability_conformance",),
    )
    delivery = BindingDelivery.create(
        binding_definition_ref=binding.binding_definition_ref,
        binding_definition_digest=binding.digest,
        logical_entrypoint="mail.messages.manage.google-gmail",
        package={
            "kind": "skill",
            "id": provider_id,
            "version": "1.2.3",
            "digest": "sha256:" + "d" * 64,
        },
        physical_member="handlers/main.py",
    )
    catalog = PortableContractCatalog(
        service.state_dir / "capability-binding-state" / "portable"
    )
    for record in (capability, binding, delivery):
        catalog.put(record)
    calls = []

    def ensure_dependency(project_id, dependency_ref, *, version, relations):
        calls.append((project_id, dependency_ref, version, relations))
        return {"ok": True, "idempotent": False}

    monkeypatch.setattr(compositions, "ensure_dependency", ensure_dependency)

    result = service._ensure_portable_cbs_dependencies(
        kind="scenario",
        project_id="mail_triage",
        links={"project_ref": "project:mail_triage"},
        cbs_compilation={
            "requirements": [
                {
                    "capability_ref": capability.capability_ref,
                    "contract_range": "^1.0.0",
                }
            ]
        },
    )

    assert calls == [
        (
            "mail_triage",
            f"skill:{provider_id}",
            "==1.2.3",
            ("realizes", "uses"),
        )
    ]
    assert result[0]["source"] == "portable_cbs_shared_dependency"
    assert result[0]["capability_digest"] == capability.digest
    assert result[0]["binding_definition_digest"] == binding.digest
    assert result[0]["delivery_digest"] == delivery.digest


def test_scenario_automation_accepts_project_owned_cbs_delivery(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from adaos.domain.capability_binding_state import (
        BindingDefinition,
        BindingDelivery,
        CapabilityContract,
    )
    from adaos.services.capability_binding_state import PortableContractCatalog
    from adaos.sdk.developer import compositions

    service = _service(tmp_path)
    provider_id = "recipes_control_skill"
    provider_root = service.dev_skills_root / provider_id
    provider_root.mkdir(parents=True)
    (provider_root / "skill.yaml").write_text(
        f"name: {provider_id}\nversion: 1.2.3\n", encoding="utf-8"
    )
    _write_project_manifest(
        tmp_path / "dev",
        skill_ids=(provider_id,),
    )
    capability = CapabilityContract.create(
        capability_ref="capability:mail.messages.manage",
        version="1.0.0",
        title="Manage messages",
        operations=(
            {
                "operation_id": "list_messages",
                "input_schema": {"type": "object"},
                "output_schema": {"type": "object"},
                "errors": ["provider_unavailable"],
            },
        ),
    )
    binding = BindingDefinition.create(
        binding_definition_ref="binding-definition:mail.messages.manage.google-gmail",
        version="1.0.0",
        capability_ref=capability.capability_ref,
        capability_version=capability.version,
        entry_protocol="adaos.skill.tools.v1",
        implementation_entrypoint="mail.messages.manage.google-gmail",
        state_support=(),
        modes=("production",),
        environment_constraints={
            "profile_classes": ["local"],
            "provider_features": ["gmail_modify"],
        },
        authority_requirements=("providers.google.gmail",),
        conformance_obligations=("capability_conformance",),
    )
    delivery = BindingDelivery.create(
        binding_definition_ref=binding.binding_definition_ref,
        binding_definition_digest=binding.digest,
        logical_entrypoint="mail.messages.manage.google-gmail",
        package={
            "kind": "skill",
            "id": provider_id,
            "version": "1.2.3",
            "digest": "sha256:" + "d" * 64,
        },
        physical_member="handlers/main.py",
    )
    catalog = PortableContractCatalog(
        service.state_dir / "capability-binding-state" / "portable"
    )
    for record in (capability, binding, delivery):
        catalog.put(record)

    def reject_dependency(*args, **kwargs):
        raise AssertionError("an owned CBS delivery must not become a dependency")

    monkeypatch.setattr(compositions, "ensure_dependency", reject_dependency)

    result = service._ensure_portable_cbs_dependencies(
        kind="scenario",
        project_id="recipes",
        links={"project_ref": "project:recipes"},
        cbs_compilation={
            "requirements": [
                {
                    "capability_ref": capability.capability_ref,
                    "contract_range": "^1.0.0",
                }
            ]
        },
    )

    assert result[0]["source"] == "portable_cbs_owned_delivery"
    assert result[0]["component_ref"] == f"skill:{provider_id}"
    assert result[0]["idempotent"] is True


def test_ui_only_scenario_does_not_invent_conventional_companion_skill(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Rename one label in the approved declarative UI.",
        webspace_id="prompt-dev",
    )
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )

    assert "companion_skill_id" not in started["session"]
    assert started["session"]["companion_skill_ids"] == []
    assert task["realize_request"]["artifacts"]["companion_skill_ids"] == []
    assert not (service.dev_skills_root / "recipes_skill").exists()


def test_accepted_literal_ui_prototype_is_validated_without_codex(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    request = "Переименуй колонку Запланировано в Бэклог. Больше ничего не меняй."
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "board",
                        "layout": {
                            "version": 2,
                            "pattern": "task-flow",
                            "density": "comfortable",
                            "contentWidth": "fluid",
                            "scroll": "page",
                            "regions": [
                                {
                                    "id": "main",
                                    "role": "main",
                                    "presentation": {
                                        "wide": "pane",
                                        "compact": "stack",
                                    },
                                }
                            ],
                        },
                        "widgets": [
                            {
                                "id": "tasks",
                                "type": "collection.board",
                                "area": "main",
                                "inputs": {
                                    "lanes": [
                                        {"id": "planned", "label": "Бэклог"},
                                        {"id": "doing", "label": "В работе"},
                                    ],
                                    "laneKey": "status",
                                    "titleKey": "title",
                                },
                                "dataSource": {"kind": "static", "value": []},
                            }
                        ],
                    }
                }
            }
        },
    }
    source = service.dev_scenarios_root / "recipes" / "webui.json"
    source.write_text(json.dumps(webui, ensure_ascii=False), encoding="utf-8")
    manifest_path = service.dev_scenarios_root / "recipes" / "scenario.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["ui"] = {"manifest": "webui.json"}
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False),
        encoding="utf-8",
    )
    acceptance = {
        "decision": "accepted",
        "digest": "sha256:" + "1" * 64,
        "webui_digest": prototype_webui_digest(webui),
        "prototype_resources": [],
        "deterministic_evaluation": evaluate_ui_request(request, webui),
    }
    monkeypatch.setattr(
        type(service._workflow()),
        "require_current_prototype_acceptance",
        lambda self, object_type, object_id: acceptance,
    )

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief=request,
        webspace_id="prompt-dev",
    )

    task = service.factory.read_task(started["session"]["current_task_id"])
    assert started["session"]["context_control"]["model_call_expected"] is False
    assert task["realize_request"]["constraints"]["mode"] == (
        "accepted_prototype_validation"
    )
    assert (
        task["realize_request"]["artifacts"]["repair_hints"]["validation_only"] is True
    )
    assert task["result"]["execution_strategy"] == "validation_only"
    assert task["result"]["no_source_change"] is True
    assert json.loads(source.read_text(encoding="utf-8")) == webui


def test_accepted_prototype_validation_rejects_stale_or_broad_acceptance(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "scenario"
    source_root.mkdir()
    webui = {"schema": "adaos.webui.v1"}
    (source_root / "webui.json").write_text(json.dumps(webui), encoding="utf-8")
    acceptance = {
        "decision": "accepted",
        "webui_digest": prototype_webui_digest(webui),
        "prototype_resources": [],
        "deterministic_evaluation": {
            "ok": True,
            "qualification": {"requirements": {}},
            "capability_validation": {"ok": True},
            "postconditions": [],
        },
    }

    result = _accepted_prototype_validation_brief(
        kind="scenario",
        object_id="recipes",
        source_root=source_root,
        prototype_acceptance=acceptance,
        implementation_brief="Build a complete application.",
        iteration_instruction="",
    )

    assert result == {}


@pytest.mark.parametrize("semantic", [False, True])
def test_writable_resource_prototype_materializes_project_owned_provider_skill(
    tmp_path: Path,
    monkeypatch,
    semantic: bool,
) -> None:
    from adaos.sdk.developer import compositions

    service = _service(tmp_path)
    acceptance = {
        "deterministic_evaluation": {
            "qualification": {
                "requirements": {
                    "resource_query": True,
                    "operation_kinds": ["create", "update", "delete"],
                }
            }
        }
    }
    if semantic:
        acceptance = {
            "prototype_resources": [
                {"resource_type": "prototype.entries"},
                {"resource_type": "prototype.locale_dictionaries"},
            ],
            "deterministic_evaluation": {
                "qualification": {"requirements": {"prototype_resource": True}}
            },
        }
    monkeypatch.setattr(
        type(service._workflow()),
        "require_current_prototype_acceptance",
        lambda self, object_type, object_id: acceptance,
    )

    def ensure_owned_component(project_id: str, component_ref: str):
        assert project_id == "recipes"
        assert component_ref == "skill:recipes_skill"
        _write_project_manifest(tmp_path / "dev", skill_ids=("recipes_skill",))
        return {"ok": True, "idempotent": False, "project": {"id": project_id}}

    monkeypatch.setattr(compositions, "ensure_owned_component", ensure_owned_component)

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the accepted writable recipe board.",
        confirmed_technical_application_id="recipes",
        webspace_id="prompt-dev",
        links={"project_ref": "project:recipes"},
    )
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )

    assert started["session"]["companion_skill_ids"] == ["recipes_skill"]
    assert (service.dev_skills_root / "recipes_skill" / "skill.yaml").is_file()
    assert task["realize_request"]["artifacts"]["companion_skill_ids"] == [
        "recipes_skill"
    ]
    assert "skills/recipes_skill/" in task["forge"]["sparse_paths"]
    assert started["session"]["created_artifacts"][0]["source"] == (
        "accepted_resource_provider_scaffold"
    )
    brief = "Implement the accepted writable recipe board."
    assert started["session"]["implementation_brief"] == brief
    for name in ("skill.yaml", "builder.draft.json"):
        metadata = (service.dev_skills_root / "recipes_skill" / name).read_text(
            encoding="utf-8"
        )
        assert brief not in metadata
        assert "project:recipes" in metadata


def test_locale_evidence_alone_does_not_require_a_resource_provider():
    assert not BuilderAutomationService._prototype_requires_resource_provider(
        {"prototype_resources": [{"resource_type": "prototype.locale_dictionaries"}]}
    )


def test_resource_provider_repair_uses_durable_companion_before_invalid_project(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from adaos.sdk.developer import compositions

    service = _service(tmp_path)
    provider = service.dev_skills_root / "recipes_skill"
    provider.mkdir(parents=True)
    (provider / "skill.yaml").write_text(
        "name: recipes_skill\nversion: 0.1.0\n",
        encoding="utf-8",
    )
    project = service.dev_scenarios_root.parent / "projects" / "recipes"
    project.mkdir(parents=True, exist_ok=True)
    (project / "project.yaml").write_text(
        """schema: adaos.project.v1
kind: project
id: recipes
application_permissions: invalid
""",
        encoding="utf-8",
    )

    def unexpected_ownership_write(*_args, **_kwargs):
        raise AssertionError("repair continuation must not rewrite invalid Project pre-model")

    monkeypatch.setattr(
        compositions,
        "ensure_owned_component",
        unexpected_ownership_write,
    )

    created = service._ensure_resource_provider_companion(
        kind="scenario",
        project_id="recipes",
        links={"project_ref": "project:recipes"},
        prototype_acceptance={
            "deterministic_evaluation": {
                "qualification": {
                    "requirements": {
                        "resource_query": True,
                        "operation_kinds": ["create"],
                    }
                }
            }
        },
        known_companion_skill_ids=["recipes_skill"],
    )

    assert created == []


def test_automation_history_is_read_on_demand_while_current_checkpoint_stays_compatible(tmp_path, monkeypatch):
    import copy

    service = _service(tmp_path)
    current_ref = "artifact://context/sha256/" + "a" * 64
    historical_ref = "artifact://context/sha256/" + "b" * 64
    artifacts = {current_ref: {"delivery": {"status": "checkpoint"}}}
    reads = []

    def read(ref):
        reads.append(ref)
        assert ref in artifacts, "Ordinary progress must not expand historical archives"
        return copy.deepcopy(artifacts[ref])

    monkeypatch.setattr(type(service), "_contexts", lambda _self: SimpleNamespace(get_artifact=read))
    session = {
        "completion_readiness": {"workflow_checkpoint": {"workflow_ref": current_ref}},
        "completion_history": [{"task_id": "previous", "workflow_checkpoint": {"workflow_ref": historical_ref}}],
    }
    hydrated = service._hydrate_session_compatibility(session)
    assert reads == [current_ref]
    assert hydrated["completion_readiness"]["workflow_checkpoint"]["workflow"] == artifacts[current_ref]
    assert hydrated["completion_history"] == session["completion_history"]

    artifacts[historical_ref] = {"delivery": {"status": "accepted"}}
    selected = service._hydrate_readiness_compatibility(hydrated["completion_history"][0])
    assert selected["workflow_checkpoint"]["workflow"] == artifacts[historical_ref]
    assert reads == [current_ref, historical_ref]


def test_persisted_automation_state_drops_singular_companion_alias(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "companion_skill_id": "legacy_skill",
        "companion_skill_ids": [],
        "status": "completed",
    }

    persisted = service._persistence_projection(session)
    hydrated = service._hydrate_session_compatibility(session)

    assert "companion_skill_id" not in persisted
    assert "companion_skill_id" not in hydrated
    assert persisted["companion_skill_ids"] == []


def test_scenario_automation_ignores_unowned_snapshot_companions(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    snapshot = (
        service.state_dir
        / "builder"
        / "workflow_snapshots"
        / "scenario"
        / "recipes"
        / "automation"
    )
    snapshot.mkdir(parents=True)
    (snapshot / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "recipes",
                "version": "0.2.0",
                "depends": ["recipes_skill", "recipes_control_skill"],
                "runtime": {
                    "skills": {
                        "required": ["recipes_skill", "recipes_control_skill"],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    companions = service._resolve_companion_skill_ids("scenario", "recipes")

    assert companions == []


def test_project_owned_skill_resolves_application_scenario_as_validation_input(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    skill_root = service.dev_skills_root / "recipes_skill"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        "name: recipes_skill\nversion: 0.1.0\n", encoding="utf-8"
    )
    _write_project_manifest(tmp_path / "dev", skill_ids=("recipes_skill",))

    scenarios = service._resolve_project_application_scenario_ids(
        project_id="recipes",
        component_ref="skill:recipes_skill",
    )

    assert scenarios == ["recipes"]
    assert service._resolve_project_application_scenario_ids(
        project_id="recipes",
        component_ref="skill:foreign_skill",
    ) == []


def test_skill_automation_snapshots_owned_siblings_without_granting_edit_authority(tmp_path, monkeypatch):
    service = _service(tmp_path)
    for skill_id in ("recipes_skill", "recipes_control_skill"):
        service.workspace_service.developer_service.create_skill(skill_id)
    _write_project_manifest(tmp_path / "dev", skill_ids=("recipes_skill", "recipes_control_skill"))
    service.background = True
    monkeypatch.setattr(BuilderAutomationService, "_launch_worker", lambda *a, **kw: None)
    service._workflow().transition("skill", "recipes_skill", "plan_change_set", actor="test.owner",
        metadata={"confirmed": True, "change_set_id": "communication-repair",
            "request": "Repair the skill implementation, not its UI.",
            "issues": [{"issue_id": "communication", "lane": "automation", "title": "Communication repair",
                        "acceptance_criteria": ["Owned sources available; sibling edit authority unchanged"]}]})
    started = service.start_from_execute(object_type="skill", object_id="recipes_skill",
        confirmed_technical_application_id="recipes", links={"project_ref": "project:recipes"},
        implementation_brief="Repair only the owning skill communication behavior; keep all sibling sources read-only.",
        webspace_id="prompt-dev")
    task = service.factory.read_task(started["session"]["current_task_id"])
    snapshot = task["forge"]["source_snapshot"]
    assert "recipes_control_skill" in json.dumps(snapshot)
    sparse = task["forge"]["sparse_paths"]
    assert "skills/recipes_skill/" in sparse
    # The actual edit contract is in Forge repo admission, not inferred from sources.
    assert "skills/recipes_control_skill/" not in sparse


def test_companion_manifest_maintenance_is_explicit_owned_and_source_bound(tmp_path):
    service = _service(tmp_path)
    for skill_id in ("recipes_skill", "recipes_control_skill", "foreign_skill"):
        service.workspace_service.developer_service.create_skill(skill_id)
    _write_project_manifest(tmp_path / "dev", skill_ids=("recipes_skill", "recipes_control_skill"))
    session = {"object_type": "skill", "object_id": "recipes_skill", "project_ref": "project:recipes"}
    value = {"skill_ids": ["recipes_control_skill"], "reason": "Explicit application maintenance request",
             "source_message_ids": ["message:user-request"]}
    admitted = service._admit_companion_manifest_changes(session, value)
    assert admitted["sources"] == {"recipes_control_skill": "sha256:" + hashlib.sha256(
        (service.dev_skills_root / "recipes_control_skill/skill.yaml").read_bytes()).hexdigest()}
    for skill_id in ("foreign_skill", "recipes_skill", "../escape"):
        with pytest.raises(ValueError, match="outside the owned"):
            service._admit_companion_manifest_changes(session, {**value, "skill_ids": [skill_id]})
    with pytest.raises(ValueError, match="outside the owned"):
        service._admit_companion_manifest_changes({**session, "object_id": "foreign_skill"}, value)
    with pytest.raises(ValueError, match="bounded explicit"):
        service._admit_companion_manifest_changes(session, {**value, "source_message_ids": []})


def test_skill_ui_correction_requires_owned_application_and_does_not_accept_prototype(tmp_path):
    service = _service(tmp_path)
    _write_project_manifest(tmp_path / "dev", skill_ids=("recipes_skill",))
    before = service._workflow().describe("scenario", "recipes")["prototype"]
    session = {"object_type": "skill", "object_id": "recipes_skill", "project_ref": "project:recipes"}
    authority = {"reason": "Explicit user authorized necessary binding corrections, preserving design.",
                 "source_message_ids": ["message:user-approval"]}
    admitted = service._admit_followup_ui_change(session, authority)
    assert admitted["project_id"] == "recipes"
    expected = hashlib.sha256((service.dev_scenarios_root / "recipes/webui.json").read_bytes()).hexdigest()
    assert admitted["base_prototype_revision"] == "sha256:" + expected
    assert service._workflow().describe("scenario", "recipes")["prototype"] == before
    with pytest.raises(ValueError, match="unambiguous owned"):
        service._admit_followup_ui_change({**session, "object_id": "foreign"}, authority)


def test_scenario_automation_keeps_published_companions_outside_project_envelope(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    assert service.workspace_service is not None
    assert service.workspace_service.scenarios_root is not None
    publication = Path(service.workspace_service.scenarios_root) / "recipes"
    publication.mkdir(parents=True)
    (publication / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "recipes",
                "version": "0.4.0",
                "depends": ["recipes_skill", "recipes_control_skill"],
                "runtime": {
                    "skills": {
                        "required": ["recipes_skill", "recipes_control_skill"],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (publication / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"application": {}}}),
        encoding="utf-8",
    )

    companions = service._resolve_companion_skill_ids("scenario", "recipes")
    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Preserve the installed behavior while applying the approved prototype.",
        webspace_id="prompt-dev",
    )
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )

    assert companions == []
    assert task["realize_request"]["artifacts"]["companion_skill_ids"] == companions
    attachment = next(
        item
        for item in task["forge"]["source_snapshot"]["attachments"]
        if item["name"] == "current_publication"
    )
    assert attachment["target_path"] == "scenarios/recipes/.builder_current_publication"
    task_prompt = (
        tmp_path / "runs" / started["session"]["current_task_id"] / "input" / "task.md"
    ).read_text(encoding="utf-8")
    assert (
        "immutable reference for established capabilities and bindings" in task_prompt
    )
    assert "accepted Prototype, not that older publication" in task_prompt
    assert "without restoring the older UI" in task_prompt
    assert not (
        service.dev_scenarios_root / "recipes" / ".builder_current_publication"
    ).exists()


def test_scenario_automation_keeps_installed_only_skill_outside_mutable_envelope(
    tmp_path: Path,
) -> None:
    from adaos.services.skill_factory_sources import materialize_source_snapshot

    service = _service(tmp_path)
    assert service.workspace_service is not None
    assert service.workspace_service.skills_root is not None
    workspace_skill = Path(service.workspace_service.skills_root) / "voice_chat_skill"
    workspace_skill.mkdir(parents=True)
    (workspace_skill / "skill.yaml").write_text(
        yaml.safe_dump(
            {"name": "voice_chat_skill", "version": "1.0.0"}, sort_keys=False
        ),
        encoding="utf-8",
    )
    _write_project_manifest(
        service.dev_scenarios_root.parent,
        skill_ids=("recipes_skill",),
        dependency_skill_ids=("voice_chat_skill",),
    )
    # Source creation is explicit setup. Missing owned source is no longer
    # silently replaced by an empty scaffold during Automation materialization.
    service.workspace_service.create_draft(kind='skill', artifact_id='recipes_skill',
        source_idea='Create the initial explicitly selected owned implementation.')

    published_companion = Path(service.workspace_service.skills_root) / "recipes_skill"
    for installed_skill in (published_companion, workspace_skill):
        contracts = installed_skill / "contracts"
        contracts.mkdir(parents=True)
        (contracts / "capability.contract.json").write_text('{"title":"Published"}', encoding="utf-8")
        (contracts / "binding.definition.json").write_text('{"version":"1.0.0"}', encoding="utf-8")
    (published_companion / "internal_notes.txt").write_text("Outside the contract directory", encoding="utf-8")

    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the owned recipe behavior against installed chat APIs.",
        webspace_id="prompt-dev",
    )
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == started["session"]["current_task_id"]
    )

    assert started["session"]["companion_skill_ids"] == ["recipes_skill"]
    assert task["realize_request"]["artifacts"]["companion_skill_ids"] == [
        "recipes_skill"
    ]
    assert "skills/voice_chat_skill/" not in task["forge"]["sparse_paths"]
    assert not (service.dev_skills_root / "voice_chat_skill").exists()

    snapshot = task["forge"]["source_snapshot"]
    portable_attachments = [
        row for row in snapshot["attachments"] if row["name"].startswith("current_publication_cbs_")
    ]
    assert [row["name"] for row in portable_attachments] == ["current_publication_cbs_recipes_skill"]
    workbench = tmp_path / "prepared"
    materialize_source_snapshot(state_dir=service.state_dir, reference=snapshot, workspace=workbench)
    retained = workbench / portable_attachments[0]["target_path"]
    assert sorted(path.name for path in retained.iterdir()) == [
        "binding.definition.json", "capability.contract.json",
    ]
    assert (retained / "capability.contract.json").read_bytes() == (
        published_companion / "contracts/capability.contract.json"
    ).read_bytes()
    assert not (workbench / "skills/recipes_skill/contracts/capability.contract.json").exists()


def test_missing_known_project_source_is_not_replaced_by_automation_scaffold(tmp_path):
    service = _service(tmp_path)
    _write_project_manifest(service.dev_scenarios_root.parent, skill_ids=('recipes_skill',))
    with pytest.raises(FileNotFoundError):
        service._ensure_automation_artifacts_created(kind='scenario', project_id='recipes',
            companion_skill_ids=('recipes_skill',), implementation_brief='Evolve the existing Project.')
    assert not (service.dev_skills_root / 'recipes_skill').exists()


def test_followup_refreshes_companions_from_project_manifest(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the first functional recipe edition.",
        webspace_id="prompt-dev",
    )
    assert service.workspace_service is not None
    assert service.workspace_service.scenarios_root is not None
    assert service.workspace_service is not None
    service.workspace_service.create_draft(
        kind="skill",
        artifact_id="recipes_skill",
        source_idea="Existing published recipe dependency.",
        template_id="skill_default",
    )
    _write_project_manifest(
        service.dev_scenarios_root.parent,
        skill_ids=("recipes_skill", "recipes_control_skill"),
    )
    assert service.workspace_service is not None
    service.workspace_service.create_draft(
        kind="skill",
        artifact_id="recipes_control_skill",
        source_idea="Existing published control dependency.",
        template_id="skill_default",
    )

    followed = service.submit_turn(
        text="Apply the next approved prototype without dropping published behavior.",
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
    )
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )

    assert followed["session"]["companion_skill_ids"] == [
        "recipes_skill",
        "recipes_control_skill",
    ]
    assert task["realize_request"]["artifacts"]["companion_skill_ids"] == [
        "recipes_skill",
        "recipes_control_skill",
    ]


@pytest.mark.parametrize("operation", [
    {"op": "replace_text", "old": "????", "new": "Valid text"},
    {"op": "json_replace", "expected": "????", "value": "Valid text"},
])
def test_exact_repair_may_replace_corrupt_preconditions_but_never_propose_corrupt_text(operation):
    brief = {"schema": "adaos.dev_ticket.autonomous_repair_brief.v1", "summary": "Repair damaged source",
             "repair_hints": {"target_files": ["scenarios/demo/webui.json"], "structured_edits": {
                 "schema": "adaos.builder.structured_edit_set.v1", "operations": [operation]}}}
    automation_module._reject_transport_corruption(json.dumps(brief), field="repair")
    operation["new" if operation["op"] == "replace_text" else "value"] = "????"
    with pytest.raises(ValueError, match="transport-corrupted"):
        automation_module._reject_transport_corruption(json.dumps(brief), field="repair")
    operation["new" if operation["op"] == "replace_text" else "value"] = "Valid text"
    brief["summary"] = "????"
    with pytest.raises(ValueError, match="transport-corrupted"):
        automation_module._reject_transport_corruption(json.dumps(brief), field="repair")


@pytest.mark.parametrize("corrupted", ["???????? ??????", "Damaged \ufffd text"])
def test_automation_start_rejects_transport_corrupted_brief_before_writes(
    tmp_path: Path,
    corrupted: str,
) -> None:
    service = _service(tmp_path)

    with pytest.raises(ValueError, match="transport-corrupted"):
        service.start_from_execute(
            object_type="scenario",
            object_id="recipes",
            implementation_brief=corrupted,
            webspace_id="prompt-dev",
        )

    assert service.get_session("scenario", "recipes") is None


def test_automation_followup_rejects_transport_corrupted_text_before_iteration(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )

    with pytest.raises(ValueError, match="transport-corrupted"):
        service.submit_turn(
            text="???? broken follow-up",
            object_type="scenario",
            object_id="recipes",
            webspace_id="prompt-dev",
        )

    current = service.get_session("scenario", "recipes")
    assert current is not None
    assert current["iteration"] == 0
    assert current["change_id"] == started["session"]["change_id"]


def test_completed_automation_routes_chat_to_next_codex_iteration(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )

    predecessor = service.get_session('scenario', 'recipes')
    predecessor['browser_feedback_repair_count'] = 2
    service._save_session(predecessor)

    turn = service.submit_turn(
        text="Add filtering by cooking time.", webspace_id="prompt-dev"
    )

    assert turn["handled"] is True
    assert turn["status"] == "automation_queued"
    status = service.status(object_type="scenario", object_id="recipes")
    assert status["session"]["status"] == "completed"
    assert status["session"]["iteration"] == 1
    assert status['session']['browser_feedback_repair_count'] == 0
    assert status['session']['browser_feedback_repair_episodes'][-1]['repair_count'] == 2
    assert status["session"]["turns"][0]["text"] == "Add filtering by cooking time."
    assert len(status["session"]["task_history"]) == 2
    assert status["session"]["change_id"] != started["session"]["change_id"]
    assert status["session"]["change_history"] == [started["session"]["change_id"]]
    assert status["session"]["change_id"] in status["session"]["task"]["request_id"]
    workflow = service._workflow().describe("scenario", "recipes")
    assert workflow["automation"]["iteration"] == 2
    assert workflow["automation"]["status"] == "working"
    assert workflow["history"][-1]["action"] == "automation_iteration_started"


def test_completed_automation_rebinds_to_approved_successor_change(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    first_change_id = "CS-recipes-initial"
    second_change_id = "CS-recipes-reviewed-repair"
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": first_change_id,
            "request": "Implement recipe search.",
            "issues": [
                {
                    "issue_id": "recipe-search",
                    "title": "Implement recipe search",
                    "lane": "automation",
                    "acceptance_criteria": ["A recipe can be found by name."],
                }
            ],
        },
    )
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    service._workflow().transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"task_id": "task.initial", "version": "0.1.1"},
    )
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": second_change_id,
            "supersedes_change_set_id": first_change_id,
            "request": "Repair the reviewed input policy defect.",
            "issues": [
                {
                    "issue_id": "input-policy",
                    "title": "Use the governed input policy",
                    "lane": "automation",
                    "acceptance_criteria": [
                        "The runner selects its input solely from profile_conditions.input_policy.source."
                    ],
                }
            ],
        },
    )

    predecessor = service.get_session("scenario", "recipes")
    assert predecessor is not None
    predecessor["prototype_acceptance"] = {
        "schema": "adaos.builder.prototype_acceptance.v1",
        "acceptance_id": "acceptance:predecessor",
        "change_id": first_change_id,
    }
    service._save_session(predecessor)

    followed = service.submit_turn(
        text="Apply the approved input-policy repair.",
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
    )

    assert followed["status"] == "automation_queued"
    assert followed["session"]["change_set_id"] == second_change_id
    assert followed["session"]["canonical_change_id"] == second_change_id
    assert followed["session"]["change_set_history"] == [first_change_id]
    task = next(
        item
        for item in service.factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == followed["session"]["current_task_id"]
    )
    request = task["realize_request"]
    assert request["links"]["change_set_id"] == second_change_id
    assert request["links"]["canonical_change_id"] == second_change_id
    assert request["artifacts"]["prototype_acceptance"] is None
    assert (
        _realize_content_artifact(service, task, "context_packet")["change"][
            "change_id"
        ]
        == second_change_id
    )
    assert request["artifacts"]["change_set"]["issues"][0]["issue_id"] == "input-policy"


def test_fresh_change_replaces_terminal_session_from_canonical_ready_state(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    first_change_id = "CS-recipes-initial"
    second_change_id = "CS-recipes-successor"
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": first_change_id,
            "request": "Implement recipe search.",
            "issues": [
                {
                    "issue_id": "recipe-search",
                    "title": "Implement recipe search",
                    "lane": "automation",
                    "acceptance_criteria": ["A recipe can be found by name."],
                }
            ],
        },
    )
    first = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
        change_set_id=first_change_id,
    )
    assert first["session"]["status"] == "queued"
    assert (
        service.status(object_type="scenario", object_id="recipes")["session"]["status"]
        == "completed"
    )
    service._workflow().transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"task_id": "task.initial", "version": "0.1.1"},
    )

    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": second_change_id,
            "supersedes_change_set_id": first_change_id,
            "request": "Implement the accepted successor contract.",
            "issues": [
                {
                    "issue_id": "successor-contract",
                    "title": "Implement the accepted successor contract",
                    "lane": "automation",
                    "acceptance_criteria": [
                        "The successor contract passes verification."
                    ],
                }
            ],
        },
    )

    # Simulate a Change planned before the compatibility-head reset existed:
    # the canonical instance is automation_ready while legacy fields still
    # describe the published/completed predecessor.
    workflow_service = service._workflow()
    legacy_state = workflow_service._read_state("scenario", "recipes")
    legacy_state["workflow"]["active_phase"] = "automation"
    legacy_state["workflow"]["automation"] = {
        "status": "completed",
        "iteration": 1,
        "head_task_id": "task.predecessor",
    }
    legacy_state["workflow"]["delivery"] = {"status": "published"}
    workflow_service._write_state("scenario", "recipes", legacy_state)

    successor = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the accepted successor contract.",
        webspace_id="prompt-dev",
        change_set_id=second_change_id,
    )

    assert successor["session"]["status"] == "queued"
    completed = service.status(object_type="scenario", object_id="recipes")["session"]
    assert completed["status"] == "completed"
    assert completed["change_set_id"] == second_change_id
    assert completed["implementation_brief"] == (
        "Implement the accepted successor contract."
    )
    service._workflow().transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"task_id": "task.successor", "version": "0.1.2"},
    )
    assert (
        service._workflow().describe("scenario", "recipes")["governed"]["state"]
        == "verification"
    )


def test_fresh_change_replaces_stale_active_projection_of_terminal_task(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    first_change_id = "CS-recipes-stale-predecessor"
    second_change_id = "CS-recipes-stale-successor"
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": first_change_id,
            "request": "Implement the predecessor.",
            "issues": [
                {
                    "issue_id": "predecessor",
                    "title": "Implement the predecessor",
                    "lane": "automation",
                    "acceptance_criteria": ["The predecessor is implemented."],
                }
            ],
        },
    )
    first = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the predecessor.",
        webspace_id="prompt-dev",
        change_set_id=first_change_id,
    )
    predecessor_task_id = first["session"]["current_task_id"]
    assert service.factory.read_task(predecessor_task_id)["status"] == "completed"

    # Persist the projection exactly as it can remain when the worker finishes
    # but no status reader has reconciled its terminal Factory task yet.
    stale = service.get_session("scenario", "recipes")
    assert stale is not None
    stale["status"] = "queued"
    service._save_session(stale)
    service._workflow().transition(
        "scenario",
        "recipes",
        "automation_completed",
        metadata={"task_id": predecessor_task_id, "version": "0.1.1"},
    )
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": second_change_id,
            "supersedes_change_set_id": first_change_id,
            "request": "Implement the successor.",
            "issues": [
                {
                    "issue_id": "successor",
                    "title": "Implement the successor",
                    "lane": "automation",
                    "acceptance_criteria": ["The successor is implemented."],
                }
            ],
        },
    )

    successor = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the successor.",
        webspace_id="prompt-dev",
        change_set_id=second_change_id,
    )

    assert successor["duplicate"] is False
    assert successor["session"]["current_task_id"] != predecessor_task_id
    assert successor["session"]["change_set_id"] == second_change_id
    assert successor["session"]["task_history"] == [
        successor["session"]["current_task_id"]
    ]


def test_fresh_change_resets_higher_iteration_terminal_predecessor(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    first_change_id = "CS-recipes-high-iteration-predecessor"
    second_change_id = "CS-recipes-high-iteration-successor"
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": first_change_id,
            "request": "Implement the predecessor.",
            "issues": [
                {
                    "issue_id": "predecessor",
                    "title": "Implement the predecessor",
                    "lane": "automation",
                    "acceptance_criteria": ["The predecessor is implemented."],
                }
            ],
        },
    )
    first = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the predecessor.",
        webspace_id="prompt-dev",
        change_set_id=first_change_id,
    )
    predecessor = service.status(
        object_type="scenario", object_id="recipes"
    )["session"]
    predecessor["iteration"] = 5
    predecessor["status"] = "failed"
    service._save_session(predecessor)
    service._workflow().transition(
        "scenario",
        "recipes",
        "automation_failed",
        metadata={"task_id": first["session"]["current_task_id"]},
    )
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": second_change_id,
            "supersedes_change_set_id": first_change_id,
            "request": "Implement the successor.",
            "issues": [
                {
                    "issue_id": "successor",
                    "title": "Implement the successor",
                    "lane": "automation",
                    "acceptance_criteria": ["The successor is implemented."],
                }
            ],
        },
    )

    successor = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement the successor.",
        webspace_id="prompt-dev",
        change_set_id=second_change_id,
    )

    assert successor["duplicate"] is False
    assert successor["session"]["iteration"] == 0
    assert successor["session"]["change_set_id"] == second_change_id
    persisted = service.get_session("scenario", "recipes")
    assert persisted is not None
    assert persisted["current_task_id"] == successor["session"]["current_task_id"]
    assert persisted["change_set_id"] == second_change_id


def test_failed_change_restart_resets_higher_iteration_session(tmp_path: Path) -> None:
    service = _service(tmp_path)
    change_id = "CS-recipes-restart"
    service._workflow().transition(
        "scenario",
        "recipes",
        "plan_change_set",
        metadata={
            "change_set_id": change_id,
            "request": "Implement recipes.",
            "issues": [
                {
                    "issue_id": "recipes",
                    "title": "Implement recipes",
                    "lane": "automation",
                    "acceptance_criteria": ["Recipes are implemented."],
                }
            ],
        },
    )
    first = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipes.",
        webspace_id="prompt-dev",
        change_set_id=change_id,
    )
    failed = service.status(object_type="scenario", object_id="recipes")["session"]
    failed["iteration"] = 5
    failed["status"] = "failed"
    service._save_session(failed)
    service._workflow().transition(
        "scenario",
        "recipes",
        "automation_failed",
        metadata={"task_id": first["session"]["current_task_id"]},
    )

    restarted = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Retry the same accepted Change.",
        webspace_id="prompt-dev",
        change_set_id=change_id,
    )

    assert restarted["duplicate"] is False
    assert restarted["session"]["iteration"] == 0
    assert restarted["session"]["current_task_id"] != first["session"][
        "current_task_id"
    ]
    persisted = service.get_session("scenario", "recipes")
    assert persisted is not None
    assert persisted["current_task_id"] == restarted["session"]["current_task_id"]


def test_followup_invalidates_checkpoint_before_queueing_next_iteration(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    service._workflow().transition(
        "scenario", "recipes", "automation_completed", metadata={"task_id": "task.1"}
    )
    service._workflow().transition(
        "scenario",
        "recipes",
        "checkpoint_recorded",
        metadata={
            "confirmed": True,
            "change_id": "checkpoint-1",
            "package_digest": "sha256:" + "1" * 64,
            "source_revision": "a" * 40,
        },
    )

    turn = service.submit_turn(
        text="Repair the reviewed acceptance failure.",
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
    )

    workflow = service._workflow().describe("scenario", "recipes")
    assert turn["status"] == "automation_queued"
    assert [item["action"] for item in workflow["history"][-2:]] == [
        "candidate_stale",
        "automation_iteration_started",
    ]
    assert workflow["delivery"]["stale_reason"] == "automation_iteration_requested"


def test_duplicate_queued_start_relaunches_orphaned_worker(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "companion_skill_ids": ["recipes_skill"],
        "webspace_id": "prompt-dev",
        "status": "queued",
        "current_task_id": "task.queued",
    }
    service._save_session(session)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: (_ for _ in ()).throw(KeyError(_task_id))
    )
    launched: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_launch_worker",
        lambda self, session_id: launched.append(session_id),
    )

    result = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
        conversation_id="conv.builder.recipes",
    )

    assert result["duplicate"] is True
    assert result["worker_relaunched"] is True
    assert launched == ["automation.scenario.recipes"]
    assert result["session"]["conversation_id"] == "conv.builder.recipes"
    assert result["session"]["workflow_start_reconciled_at"]
    assert (
        service._workflow().describe("scenario", "recipes")["governed"]["state"]
        == "automation_waiting"
    )


def test_followup_backfills_conversation_before_terminal_notification(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    notified: list[str] = []

    def notify(self, session):
        notified.append(str(session.get("conversation_id") or ""))
        return dict(session)

    monkeypatch.setattr(BuilderAutomationService, "_notify_completed_session", notify)

    service.submit_turn(
        text="Add filtering by cooking time.",
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
        conversation_id="conv.builder.recipes",
    )

    assert notified == ["conv.builder.recipes"]
    current = service.get_session("scenario", "recipes")
    assert current is not None
    assert current["conversation_id"] == "conv.builder.recipes"


def test_followup_turn_clears_stale_terminal_projection(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    previous = service.get_session("scenario", "recipes")
    assert previous is not None
    previous["completion_readiness"] = {"ok": True, "completed_at": "before"}
    previous["completion_notified_task_id"] = previous["current_task_id"]
    service._save_session(previous)

    turn = service.submit_turn(
        text="Add filtering by cooking time.",
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
        expected_session_id=previous["session_id"],
        expected_iteration=previous["iteration"],
    )

    assert turn["automation"]["summary"] is None
    assert "completion_readiness" not in turn["session"]
    assert turn["session"]["completion_history"][0]["completed_at"] == "before"
    with pytest.raises(ValueError, match="expected session iteration"):
        service.submit_turn(
            text="Duplicate correction",
            object_type="scenario",
            object_id="recipes",
            expected_session_id=previous["session_id"],
            expected_iteration=previous["iteration"],
        )


def test_automation_projection_is_render_safe_and_abi_valid(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )

    result = service.projection(webspace_id="prompt-dev")

    assert result["ok"] is True
    projection = result["automation"]
    assert projection["status"] == "completed"
    assert projection["phase"] == "completed"
    assert projection["can_submit"] is True
    assert projection["project"] == {
        "type": "scenario",
        "id": "recipes",
        "companion_skill_ids": [],
    }
    assert projection["result_branch"] == result["session"]["last_result"]["branch"]
    assert projection["steps"][-1]["state"] == "completed"

    schema_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "adaos"
        / "abi"
        / "builder.automation_projection.v1.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(projection)


def test_empty_projection_disables_automation_input() -> None:
    projection = BuilderAutomationService.empty_projection(webspace_id="prompt-dev")

    assert projection["status"] == "idle"
    assert projection["can_submit"] is False
    assert projection["project"] is None


def test_failed_projection_exposes_actionable_diagnostics_and_retry(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    session = {
        "session_id": "automation.scenario.builder",
        "object_type": "scenario",
        "object_id": "builder",
        "webspace_id": "dev1-dev",
        "status": "failed",
        "current_task_id": "task.1",
        "last_failure": {
            "message": "codex_executable_not_found",
            "failure_id": "failure.task.1.cli",
            "retryable": True,
            "stage": "in_progress",
        },
        "local_run": {
            "events_path": "run/codex-live.jsonl",
            "stderr_path": "run/codex-live.stderr.log",
            "result_path": "run/result.json",
        },
    }

    projection = service.project_session(session)

    assert projection["can_submit"] is True
    assert projection["error"] == "codex_executable_not_found"
    assert projection["failure_id"] == "failure.task.1.cli"
    assert projection["retryable"] is True
    assert projection["evidence"] == {
        "local_run_ref": "skill-factory-run:task.1",
        "diagnostics_available": True,
    }
    assert all("_path" not in key for key in projection["evidence"])


def test_projection_event_is_not_reemitted_for_unchanged_status_reads(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    events: list[dict] = []
    service.event_sink = lambda payload: events.append(dict(payload))
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    event_count = len(events)
    statuses = [event["status"] for event in events]
    assert "workspace_preparing" in statuses
    assert "in_progress" in statuses
    assert "tests_running" in statuses
    assert statuses[-1] == "completed"

    service.status(object_type="scenario", object_id="recipes")
    service.status(object_type="scenario", object_id="recipes")

    assert len(events) == event_count


def test_completed_iteration_clears_stale_failure_from_session(tmp_path: Path) -> None:
    service = _service(tmp_path)
    started = service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    session = dict(started["session"])
    session["last_failure"] = {"message": "previous attempt failed"}

    refreshed = service.refresh_session(session)

    assert refreshed["status"] == "completed"
    assert "last_failure" not in refreshed


def test_refresh_recovers_terminal_orphan_once_and_finalizes_without_rerunning_codex(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service.materialize_on_completion = True
    task_id = "task.orphan"
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "companion_skill_ids": ["recipes_skill"],
        "webspace_id": "prompt-dev",
        "current_task_id": task_id,
        "status": "in_progress",
    }
    service._save_session(session)
    output_dir = Path(service.runs_root) / task_id / "output"
    assignment = output_dir.parent / "input" / "assignment.json"
    assignment.parent.mkdir(parents=True)
    assignment.write_text(json.dumps({"task_id": task_id}), encoding="utf-8")
    output_dir.mkdir(parents=True)
    (output_dir / "codex-live.jsonl").write_text(
        '{"type":"turn.completed"}\n',
        encoding="utf-8",
    )
    recovered: list[str] = []

    class _Worker:
        def recover_orphaned_codex_run(self, value: str) -> dict:
            recovered.append(value)
            return {"ok": True}

    service.worker_factory = _Worker

    def read_task(_task_id):
        completed = bool(recovered)
        return {
            "task_id": task_id,
            "status": "completed" if completed else "in_progress",
            "updated_at": "2026-07-28T15:13:00+00:00",
            "result": {"summary": "Recovered result."} if completed else None,
            "progress": [],
        }

    service.factory = SimpleNamespace(read_task=read_task)
    finalized: list[dict] = []

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        completed["completion_readiness"] = {
            "ok": True,
            "task_id": task_id,
            "completed_at": "2026-07-28T15:14:00+00:00",
        }
        completed.pop("finalizing_task_id", None)
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )

    refreshed = service.refresh_session(session)

    assert recovered == [task_id]
    assert finalized[0]["status"] == "commit_ready"
    assert finalized[0]["last_result"]["summary"] == "Recovered result."
    assert refreshed["status"] == "completed"
    assert refreshed["completion_readiness"]["ok"] is True


def test_refresh_fails_nonterminal_orphan_and_exposes_retryable_continuation(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    task_id = "task.interrupted"
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "webspace_id": "prompt-dev",
        "current_task_id": task_id,
        "status": "in_progress",
    }
    service._save_session(session)
    output_dir = Path(service.runs_root) / task_id / "output"
    output_dir.mkdir(parents=True)
    # The orphan recovery owner admits only a task with a retained assignment.
    # Without this fixture it is indistinguishable from a newly claimed task.
    (output_dir.parent / "input").mkdir()
    (output_dir.parent / "input" / "assignment.json").write_text(
        json.dumps({"task_id": task_id, "target": {"type": "scenario", "id": "recipes"}}),
        encoding="utf-8",
    )
    (output_dir / "codex-live.jsonl").write_text(
        '{"type":"item.completed"}\n', encoding="utf-8"
    )
    interrupted: list[str] = []

    class _Worker:
        def fail_orphaned_incomplete_run(self, value: str) -> dict:
            interrupted.append(value)
            return {"ok": False, "interrupted": True}

    service.worker_factory = _Worker

    def read_task(_task_id):
        failed = bool(interrupted)
        failure = {
            "failure_id": "failure.interrupted",
            "stage": "model_execution",
            "message": "Worker supervisor stopped before Codex turn completed",
            "retryable": True,
            "failure_class": "platform_failure",
            "details": {
                "classification": {
                    "schema": "adaos.builder.failure_classification.v1",
                    "failure_class": "platform_failure",
                    "candidate_checkpoint_ready": True,
                    "model_rerun_required": True,
                    "recovery_mode": "resume_preserved_candidate",
                }
            },
        }
        return {
            "task_id": task_id,
            "status": "failed" if failed else "in_progress",
            "updated_at": "2026-11-07T15:00:00+00:00",
            "progress": [],
            "failure_history": [failure] if failed else [],
        }

    service.factory = SimpleNamespace(read_task=read_task)

    refreshed = service.refresh_session(session)

    assert interrupted == [task_id]
    assert refreshed["status"] == "failed"
    assert refreshed["last_failure"]["failure_class"] == "platform_failure"
    assert refreshed["last_failure"]["retryable"] is True


def test_refresh_resumes_detached_completed_task_finalization(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service.materialize_on_completion = True
    task_id = "task.detached-complete"
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.direction",
        "object_type": "skill",
        "object_id": "direction",
        "webspace_id": "builder-calibration",
        "current_task_id": task_id,
        "finalizing_task_id": task_id,
        "status": "commit_ready",
    }
    service._save_session(session)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "completed",
            "updated_at": "2026-08-19T11:58:14+00:00",
            "result": {"summary": "Recovered validated result."},
            "progress": [],
        }
    )
    finalized: list[dict] = []

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        completed["completion_readiness"] = {
            "ok": True,
            "task_id": task_id,
            "completed_at": "2026-08-19T11:58:15+00:00",
        }
        completed.pop("finalizing_task_id", None)
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )

    refreshed = service.refresh_session(session)

    assert finalized[0]["status"] == "commit_ready"
    assert finalized[0]["last_result"]["summary"] == "Recovered validated result."
    assert refreshed["status"] == "completed"
    assert refreshed["completion_readiness"]["ok"] is True


def test_refresh_defers_finalization_while_detached_worker_owner_is_active(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service.materialize_on_completion = True
    task_id = "task.detached-owned"
    session_id = "automation.skill.direction"
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": session_id,
        "object_type": "skill",
        "object_id": "direction",
        "webspace_id": "builder-calibration",
        "current_task_id": task_id,
        "finalizing_task_id": task_id,
        "status": "commit_ready",
    }
    service._save_session(session)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "completed",
            "updated_at": "2026-08-19T14:47:38+00:00",
            "result": {"summary": "Validated result."},
            "progress": [],
        }
    )
    worker_root = (
        service.state_dir
        / "builder"
        / "automation_workers"
        / "automation.skill.direction"
    )
    worker_root.mkdir(parents=True)
    (worker_root / "launch.json").write_text(
        json.dumps(
            {
                "schema": "adaos.builder.automation_worker_launch.v1",
                "session_id": session_id,
                "pid": 4242,
                "create_time": 1234.5,
                "status": "launched",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        LocalSkillFactoryWorker,
        "_process_owner_is_active",
        staticmethod(
            lambda value: value["pid"] == 4242 and value["create_time"] == 1234.5
        ),
    )
    finalized: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_finalize_completed_session",
        lambda _service, value: finalized.append(dict(value)),
    )

    refreshed = service.refresh_session(session)

    assert finalized == []
    assert refreshed["status"] == "commit_ready"
    assert refreshed["finalizing_task_id"] == task_id
    assert refreshed["last_result"]["summary"] == "Validated result."


def test_refresh_never_projects_factory_completion_as_terminal_before_finalization(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service.materialize_on_completion = True
    task_id = "task.factory-complete"
    session_id = "automation.skill.direction"
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": session_id,
        "object_type": "skill",
        "object_id": "direction",
        "webspace_id": "builder-calibration",
        "current_task_id": task_id,
        "status": "in_progress",
    }
    service._save_session(session)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": task_id,
            "status": "completed",
            "updated_at": "2026-08-19T22:59:40+00:00",
            "result": {"summary": "Candidate validation completed."},
            "progress": [],
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_detached_worker_is_active",
        lambda _service, _session_id: True,
    )
    finalized: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_finalize_completed_session",
        lambda _service, value: finalized.append(dict(value)),
    )

    refreshed = service.refresh_session(session)
    projection = service.project_session(refreshed)

    assert finalized == []
    assert refreshed["status"] == "commit_ready"
    assert refreshed["finalizing_task_id"] == task_id
    assert projection["terminal"] is False
    assert projection["busy"] is True


def test_projection_does_not_backfill_conversation_or_notify(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    notified: list[str] = []

    def notify(self, session):
        notified.append(str(session.get("conversation_id") or ""))
        return dict(session)

    monkeypatch.setattr(BuilderAutomationService, "_notify_completed_session", notify)
    before = service.get_session('scenario', 'recipes').get('conversation_id')

    result = service.projection(
        object_type="scenario",
        object_id="recipes",
        webspace_id="prompt-dev",
        conversation_id="conv.builder.recipes",
    )

    assert result["ok"] is True
    assert notified == []
    assert (
        service.get_session("scenario", "recipes").get("conversation_id") == before
    )


def test_refresh_preserves_finalization_progress_after_worker_completion(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service.materialize_on_completion = True
    monkeypatch.setattr(
        BuilderAutomationService,
        "_detached_worker_is_active",
        lambda _service, _session_id: True,
    )
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": "task.1",
            "status": "completed",
            "updated_at": "2026-07-18T00:00:00+00:00",
            "progress": [{"status": "commit_ready", "message": "worker commit"}],
        }
    )

    refreshed = service.refresh_session(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "current_task_id": "task.1",
            "finalizing_task_id": "task.1",
            "status": "commit_ready",
            "progress": {"status": "commit_ready", "message": "Forge finalization"},
            "completion_readiness": {
                "ok": False,
                "task_id": "task.1",
                "stage": "activation",
                "stage_message": "Activating exact package",
                "completed_at": None,
            },
        }
    )

    assert refreshed["status"] == "commit_ready"
    assert refreshed["progress"]["message"] == "Forge finalization"
    assert "last_failure" not in refreshed


def test_finalization_stage_projects_durable_substage_and_heartbeat(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(automation_module, "FINALIZATION_HEARTBEAT_SECONDS", 0.01)
    events: list[dict] = []
    service.event_sink = lambda payload: events.append(dict(payload))
    current = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.direction",
        "object_type": "skill",
        "object_id": "direction",
        "current_task_id": "task.1",
        "finalizing_task_id": "task.1",
        "status": "commit_ready",
    }
    readiness = {"ok": False, "task_id": "task.1"}

    with service._finalization_stage(
        current,
        readiness,
        "activation",
        "Activating exact package",
    ):
        time.sleep(0.12)

    persisted = service.get_session("skill", "direction")
    assert persisted is not None
    assert persisted["progress"]["stage"] == "activation"
    assert persisted["progress"]["heartbeat"] >= 1
    assert persisted["completion_readiness"]["stage"] == "activation"
    assert any(
        (event.get("progress") or {}).get("heartbeat", 0) >= 1 for event in events
    )


def test_refresh_preserves_terminal_orchestration_progress_after_worker_completion(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": "task.1",
            "status": "completed",
            "updated_at": "2026-07-18T00:00:00+00:00",
            "progress": [{"status": "commit_ready", "message": "worker commit"}],
        }
    )

    refreshed = service.refresh_session(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "current_task_id": "task.1",
            "status": "completed",
            "progress": {
                "task_id": "task.1",
                "status": "completed",
                "message": "Automation result activated and checkpointed",
                "updated_at": "2026-07-18T00:01:00+00:00",
            },
            "completion_readiness": {
                "ok": True,
                "task_id": "task.1",
                "completed_at": "2026-07-18T00:01:00+00:00",
                "vcs_checkpoints": [
                    {"ok": True, "kind": "scenario", "name": "recipes"}
                ],
            },
        }
    )

    assert refreshed["status"] == "completed"
    assert refreshed["progress"]["status"] == "completed"
    assert (
        refreshed["progress"]["message"]
        == "Automation result activated and checkpointed"
    )
    assert refreshed["updated_at"] == "2026-07-18T00:01:00+00:00"


def test_session_store_rejects_stale_commit_ready_after_terminal_readiness(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    commit_ready = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.1",
        "finalizing_task_id": "task.1",
        "status": "commit_ready",
        "updated_at": "2026-08-18T02:38:55+00:00",
    }
    service._save_session(commit_ready)
    stale_projection = dict(commit_ready)
    completed = {
        **commit_ready,
        "status": "completed",
        "updated_at": "2026-08-18T02:40:45+00:00",
        "completion_readiness": {
            "ok": True,
            "task_id": "task.1",
            "completed_at": "2026-08-18T02:40:45+00:00",
            "vcs_checkpoints": [{"ok": True, "kind": "scenario", "name": "recipes"}],
        },
    }
    completed.pop("finalizing_task_id")
    service._save_session(completed)

    service._save_session(stale_projection)

    persisted = service.get_session("scenario", "recipes")
    assert persisted is not None
    assert persisted["status"] == "completed"
    assert persisted["completion_readiness"]["ok"] is True
    assert stale_projection["status"] == "completed"


def test_session_store_rejects_stale_task_head_after_browser_repair_submission(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    original = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "iteration": 2,
        "current_task_id": "task.browser-source",
        "task_history": ["task.initial", "task.browser-source"],
        "status": "commit_ready",
        "updated_at": "2026-09-24T07:03:27+00:00",
    }
    service._save_session(original)
    repair = {
        **original,
        "iteration": 3,
        "current_task_id": "task.browser-repair",
        "task_history": [
            "task.initial",
            "task.browser-source",
            "task.browser-repair",
        ],
        "status": "in_progress",
        "updated_at": "2026-09-24T07:04:03+00:00",
    }
    service._save_session(repair)

    stale_projection = dict(original)
    service._save_session(stale_projection)

    persisted = service.get_session("scenario", "recipes")
    assert persisted is not None
    assert persisted["iteration"] == 3
    assert persisted["current_task_id"] == "task.browser-repair"
    assert stale_projection["current_task_id"] == "task.browser-repair"


def test_session_store_allows_first_finalization_of_validated_task(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    validated = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.1",
        "status": "completed",
        "task": {"task_id": "task.1", "status": "completed"},
        "last_result": {"status": "completed"},
        "updated_at": "2026-08-18T02:38:55+00:00",
    }
    service._save_session(validated)
    finalizing = {
        **validated,
        "status": "commit_ready",
        "finalizing_task_id": "task.1",
        "updated_at": "2026-08-18T02:38:57+00:00",
    }

    service._save_session(finalizing)

    persisted = service.get_session("scenario", "recipes")
    assert persisted is not None
    assert persisted["status"] == "commit_ready"
    assert persisted["finalizing_task_id"] == "task.1"


def test_refresh_reconciles_legacy_false_positive_checkpoint_completion(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": "task.1",
            "status": "completed",
            "updated_at": "2026-07-18T00:00:00+00:00",
            "result": {"summary": "code complete"},
            "progress": [],
        }
    )

    refreshed = service.refresh_session(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "current_task_id": "task.1",
            "status": "completed",
            "completion_readiness": {
                "ok": True,
                "task_id": "task.1",
                "vcs_checkpoints": [
                    {"ok": False, "kind": "scenario", "name": "recipes", "error": "504"}
                ],
            },
        }
    )

    assert refreshed["status"] == "failed"
    assert refreshed["completion_readiness"]["ok"] is False
    assert refreshed["last_failure"]["stage"] == "forge_checkpoint"


def test_refresh_reconciles_completed_task_with_failed_live_readiness(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.factory = SimpleNamespace(
        read_task=lambda _task_id: {
            "task_id": "task.1",
            "status": "completed",
            "updated_at": "2026-07-18T00:00:00+00:00",
            "result": {"summary": "code complete"},
            "progress": [],
        }
    )

    refreshed = service.refresh_session(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "current_task_id": "task.1",
            "status": "completed",
            "completion_readiness": {
                "ok": False,
                "task_id": "task.1",
                "error": "ValueError: automation Preview is not available",
                "vcs_checkpoints": [
                    {"ok": True, "kind": "scenario", "name": "recipes"}
                ],
            },
        }
    )

    assert refreshed["status"] == "failed"
    assert refreshed["completion_readiness"]["ok"] is False
    assert refreshed["last_failure"]["stage"] == "live_readiness"
    assert "Preview is not available" in refreshed["last_failure"]["message"]


def test_completed_session_publishes_one_terminal_chat_message(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    published: list[dict] = []
    events: list[object] = []

    class _Bus:
        def publish(self, event) -> None:  # noqa: ANN001
            events.append(event)

    monkeypatch.setattr(
        "adaos.services.agent_context.get_ctx",
        lambda: SimpleNamespace(bus=_Bus()),
    )
    monkeypatch.setattr(
        "adaos.services.conversation_publication.publish",
        lambda **kwargs: published.append(kwargs) or {"status": "committed"},
    )
    monkeypatch.setattr(
        "adaos.services.conversation_store.get_conversation",
        lambda _: {"webspace_id": "desktop", "policy": {}},
    )
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "webspace_id": "desktop",
        "conversation_id": "conv.builder.recipes",
        "current_task_id": "task.1",
        "last_result": {"summary": "Implemented filters."},
    }

    first = service._notify_completed_session(session)
    second = service._notify_completed_session(first)

    assert len(published) == 1
    assert "Builder завершил доработку recipes" in published[0]["text"]
    assert published[0]["thread_id"] == "prompt-project:scenario:recipes"
    assert (
        published[0]["publication_key"].startswith("automation:task.1:completed:")
    )
    assert published[0]["category"] == "terminal"
    assert events == []  # Projection belongs to the single Core publication.
    assert second["completion_notified_task_id"] == "task.1"


@pytest.mark.parametrize(
    ("env_type", "expected"),
    [("dev", "локального"), ("prod", "удалённого"), ("", "удалённого")],
)
def test_automation_notification_names_the_selected_codex_route(
    tmp_path: Path, monkeypatch, env_type: str, expected: str
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(
        "adaos.services.core_update_policy.current_env_type",
        lambda: env_type or "prod",
    )

    assert service._codex_execution_label() == expected


def test_started_session_never_broadcasts_without_an_owned_conversation(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    events: list[object] = []

    class _Bus:
        def publish(self, event) -> None:  # noqa: ANN001
            events.append(event)

    monkeypatch.setattr(
        "adaos.services.agent_context.get_ctx",
        lambda: SimpleNamespace(bus=_Bus()),
    )
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.demo_metrics_skill",
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "webspace_id": "desktop",
        "current_task_id": "task.start.1",
        "iteration": 1,
    }

    first = service._notify_started_session(session)
    second = service._notify_started_session(first)

    assert events == []
    assert second.get("started_notified_task_id") is None


def test_started_session_persists_and_routes_exact_automation_input(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    appended: list[dict] = []
    events: list[object] = []

    class _Bus:
        def publish(self, event) -> None:  # noqa: ANN001
            events.append(event)

    monkeypatch.setattr(
        "adaos.services.agent_context.get_ctx",
        lambda: SimpleNamespace(bus=_Bus()),
    )
    monkeypatch.setattr(
        "adaos.services.conversation_links.ensure_builder_topic",
        lambda *args, **kwargs: {"conversation_id": "conv.builder.recipes"},
    )
    monkeypatch.setattr(
        "adaos.sdk.io.out.chat_append",
        lambda text, **kwargs: appended.append({"text": text, **kwargs})
        or {"ok": True, "persisted": True},
    )
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "webspace_id": "desktop",
        "implementation_brief": "Исправить загрузку и показать этапы.",
        "current_task_id": "task.start.2",
        "iteration": 0,
    }

    first = service._notify_started_session(session)
    second = service._notify_started_session(first)

    assert len(appended) == 1
    assert appended[0]["text"] == session["implementation_brief"]
    assert appended[0]["from_"] == "user"
    assert appended[0]["persist"] is True
    meta = appended[0]["_meta"]
    assert meta["dialog_channel_id"] == "builder"
    assert meta["thread_id"] == "prompt-project:scenario:recipes"
    assert meta["source_message_id"].startswith("builder-automation-input-")
    assert second["input_transcript_task_id"] == "task.start.2"
    assert second["conversation_id"] == "conv.builder.recipes"


def test_finalize_prepares_materialized_runtime_then_notifies(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.materialize_on_completion = True
    calls: list[str] = []
    saved: list[dict] = []

    monkeypatch.setattr(
        "adaos.services.core_update_policy.current_env_type", lambda: "dev"
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_reconcile_completed_workflow",
        lambda self, session: None,
    )

    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: calls.append("checkpoint")
        or [
            {
                "ok": True,
                "kind": "skill",
                "name": "recipes_skill",
                "version": "0.1.1",
                "commit": "forge-skill-1",
                "package_digest": "sha256:" + "2" * 64,
                "source_revision": "forge-skill-1",
            },
            {
                "ok": True,
                "kind": "scenario",
                "name": "recipes",
                "commit": "forge-1",
                "package_digest": "sha256:" + "1" * 64,
                "source_revision": "forge-1",
            },
        ],
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda self, skill_id, **kwargs: calls.append(
            f"activate:{skill_id}:{kwargs.get('expected_version') or 'candidate'}:"
            f"{kwargs.get('run_tests', True)}"
        )
        or {
            "ok": True,
            "id": skill_id,
            "version": kwargs.get("expected_version") or "0.1.0",
            "slot": "B",
        },
    )

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        def get_workspace_binding(self, source_webspace_id):  # noqa: ARG002
            return {
                "preview_target": {
                    "object_type": "scenario",
                        "object_id": "recipes",
                        "stage": "automation",
                        "revision": "task.previous",
                        "follow_active": False,
                }
            }

        def set_preview_target(self, **kwargs):  # noqa: ANN003
            calls.append(f"pin:{kwargs['target']['revision']}")
            return {"preview_target": kwargs["target"]}

        def set_active_draft(self, **kwargs):  # noqa: ANN003
            calls.append(f"select:{kwargs['runtime_scenario_id']}")
            return {}

        async def ensure_dev_webspace(self, source_webspace_id, **kwargs):  # noqa: ARG002
            calls.append("ensure")
            assert kwargs["wait_for_rebuild"] is False and kwargs["prepare_runtime"] is False
            return {
                "dev_webspace_id": "desktop-dev",
                "dev_webspace": {"ok": True, "id": "desktop-dev", "kind": "dev"},
                "runtime": {"ok": True, "webspace_id": "desktop-dev"},
            }

    class FakeBrowserFeedback:
        def evaluate(self, **kwargs):  # noqa: ANN003
            calls.append("browser_feedback")
            return {"ok": True, "status": "passed", "task_id": kwargs["task_id"]}

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.materialize_revision_via_owner",
        lambda webspace_id, **_kwargs: {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "room_prewarm": {
                "ok": True,
                "ready": True,
                "webspace_id": webspace_id,
                "owner_handoff_mode": "direct_owner_loop",
            },
        },
    )
    service.browser_feedback_service = FakeBrowserFeedback()
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: calls.append("notify") or dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "webspace_id": "desktop",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "completed",
        }
    )

    assert calls == [
        "activate:recipes_skill:candidate:True",
        "select:recipes",
        "pin:task.1",
        "ensure",
        "browser_feedback",
        "checkpoint",
        "activate:recipes_skill:0.1.1:False",
        "notify",
    ], saved[-1].get("last_failure")
    assert saved[-1]["completion_readiness"]["ok"] is True
    assert (
        saved[-1]["completion_readiness"]["materialization"]["preview_webspace_id"]
        == "desktop-dev"
    )
    assert saved[-1]["completion_readiness"]["task_id"] == "task.1"
    assert (
        saved[-1]["completion_readiness"]["vcs_checkpoints"][1]["commit"] == "forge-1"
    )
    assert (
        saved[-1]["completion_readiness"]["candidate_skills"][0]["version"] == "0.1.0"
    )
    assert (
        saved[-1]["completion_readiness"]["checkpoint_skills"][0]["version"] == "0.1.1"
    )
    assert saved[-1]["completion_readiness"]["skills"][0]["version"] == "0.1.1"
    assert (
        saved[-1]["completion_readiness"]["workflow_checkpoint"]["workflow"][
            "delivery"
        ]["status"]
        == "checkpoint"
    )
    assert saved[-1]["status"] == "completed"
    assert saved[-1]["progress"]["status"] == "completed"
    assert saved[-1]["progress"]["task_id"] == "task.1"
    progress_messages = [
        str((item.get("progress") or {}).get("message") or "") for item in saved
    ]
    assert (
        "Packaging, validating and activating DEV skill 1/1: recipes_skill"
        in progress_messages
    )
    assert (
        "Activating checkpointed DEV skill 1/1: recipes_skill 0.1.1"
        in progress_messages
    )


def test_finalize_activates_isolated_trial_after_checkpoint(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    calls: list[str] = []
    saved: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: calls.append("checkpoint")
        or [
            {
                "ok": True,
                "kind": "scenario",
                "name": "recipes",
                "commit": "forge-1",
                "package_digest": "sha256:" + "1" * 64,
                "source_revision": "forge-1",
            },
            {"ok": True, "kind": "skill", "name": "recipes_skill", "commit": "forge-skill", "version": "0.1.1",
             "source_revision": "forge-skill", "package_digest": "sha256:" + "3" * 64},
        ],
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda self, skill_id, **kwargs: calls.append(f"dev:{skill_id}")
        or {"ok": True, "slot": "B"},
    )

    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_governed_aprobation_trial",
        lambda self, session, receipt, **kwargs: calls.append("trial")
        or {
            "ok": True,
            "mode": "immutable_candidate_trial_workspace",
            "activation": {
                "status": "active",
                "runtime_binding": {
                    "kind": "isolated_trial_workspace",
                    "authority": "immutable_candidate",
                    "path": "trials/candidate.recipes",
                },
            },
            "trial": {
                "status": "trial",
                "candidate_id": "candidate.recipes",
                "candidate_digest": "sha256:" + "2" * 64,
            },
        },
    )

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        async def ensure_dev_webspace(self, source_webspace_id, **kwargs):  # noqa: ARG002
            calls.append("ensure")
            return {
                "dev_webspace_id": "desktop-dev",
                "runtime": {"ok": True, "webspace_id": "desktop-dev"},
            }

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: calls.append("notify") or dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "webspace_id": "desktop",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "completed",
            "links": {"development_ticket_id": "dticket.demo"},
            "implementation_brief": json.dumps(
                {
                    "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                    "ticket_id": "dticket.demo",
                    "policy": {"publication_required": True},
                }
            ),
        }
    )

    assert calls == [
        "dev:recipes_skill",
        "checkpoint",
        "dev:recipes_skill",
        "trial",
        "notify",
    ]
    assert saved[-1]["completion_readiness"]["aprobation"]["ok"] is True
    assert saved[-1]["completion_readiness"]["resolved_publication_gate_failures"] == []
    assert (
        saved[-1]["completion_readiness"]["aprobation"]["mode"]
        == "immutable_candidate_trial_workspace"
    )


def test_project_composition_checkpoint_reserves_one_unused_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.developer import compositions
    from adaos.services.root.service import RootDeveloperService

    service = _service(tmp_path)
    state = {
        "schema": "adaos.project.v1",
        "kind": "project",
        "id": "recipes_project",
        "version": "0.10.3",
        "components": {
            "owned": [{"ref": "scenario:recipes", "role": "primary"}, {"ref": "skill:recipes_skill", "role": "companion"}],
            "dependencies": [],
        },
    }
    replacements: list[str] = []

    def current_project() -> dict:
        payload = dict(state)
        payload["ref"] = "project:recipes_project"
        payload["source_path"] = str(tmp_path / "dev" / "projects" / "recipes_project")
        payload["manifest_digest"] = service._project_manifest_digest(payload)
        return payload

    def replace_project(project_id, value, *, expected_manifest_digest):
        assert project_id == "recipes_project"
        assert expected_manifest_digest == current_project()["manifest_digest"]
        state.clear()
        state.update(dict(value))
        replacements.append(str(state["version"]))
        return current_project()

    monkeypatch.setattr(compositions, "get", lambda _project_id: current_project())
    monkeypatch.setattr(compositions, "validate", lambda value: dict(value))
    monkeypatch.setattr(compositions, "replace", replace_project)
    monkeypatch.setattr(
        RootDeveloperService,
        "reserve_project_release_version",
        lambda self, project_id, **kwargs: {"version":"0.10.6", "status":"reserved"},
    )
    session = {
        "change_id": "builder_change.demo",
        "current_task_id": "task.demo",
        "object_type": "scenario", "object_id": "recipes",
        "links": {"development_ticket_project_ref": "project:recipes_project"},
    }
    checkpoints = [{"ok": True, "kind": "scenario", "name": "recipes"}]

    created = service._ensure_project_composition_checkpoint(
        session,
        checkpoints=checkpoints,
    )
    replayed = service._ensure_project_composition_checkpoint(
        session,
        checkpoints=checkpoints,
    )

    assert created["version"] == "0.10.6"
    assert created["duplicate"] is False
    assert replayed["version"] == "0.10.6"
    assert replayed["duplicate"] is True
    # The historical reservation was incomplete. The same exact task may
    # extend its receipt set without consuming another Project version.
    actual = service._ensure_project_composition_checkpoint(
        {**session, "companion_skill_ids": ["recipes_skill"], "validation_scope": "owned_artifacts"},
        checkpoints=[*checkpoints, {"ok": True, "kind": "skill", "name": "recipes_skill"}],
    )
    assert actual["version"] == "0.10.6" and actual["duplicate"] is True
    assert actual["checkpointed_component_refs"] == ["scenario:recipes", "skill:recipes_skill"]
    assert actual["previous_checkpointed_component_refs"] == ["scenario:recipes"]
    assert replacements == ["0.10.6"]


def test_project_composition_checkpoint_rejects_foreign_component(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.developer import compositions

    service = _service(tmp_path)
    monkeypatch.setattr(
        compositions,
        "get",
        lambda _project_id: {
            "ref": "project:recipes_project",
            "manifest_digest": "sha256:" + "1" * 64,
            "version": "0.1.0",
            "components": {
                "owned": [{"ref": "scenario:recipes", "role": "primary"}],
                "dependencies": [],
            },
        },
    )

    with pytest.raises(RuntimeError, match="does not own checkpointed components"):
        service._ensure_project_composition_checkpoint(
            {
                "change_id": "builder_change.demo",
                "links": {"development_ticket_project_ref": "project:recipes_project"},
            },
            checkpoints=[{"ok": True, "kind": "skill", "name": "foreign_skill"}],
        )


def test_finalize_scenario_only_repair_does_not_activate_unchanged_companion_skill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    calls: list[str] = []
    saved: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda self, skill_id, **kwargs: calls.append(f"dev:{skill_id}"),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: calls.append("checkpoint")
        or [
            {
                "ok": True,
                "kind": "scenario",
                "name": "recipes",
                "commit": "forge-1",
                "package_digest": "sha256:" + "1" * 64,
                "source_revision": "forge-1",
            }
        ],
    )

    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_governed_aprobation_trial",
        lambda self, session, receipt, **kwargs: {
            "ok": True,
            "mode": "immutable_candidate_trial_workspace",
            "activation": {
                "status": "active",
                "runtime_binding": {
                    "kind": "isolated_trial_workspace",
                    "authority": "immutable_candidate",
                    "path": "trials/candidate.recipes",
                },
            },
            "trial": {
                "status": "trial",
                "candidate_id": "candidate.recipes",
                "candidate_digest": "sha256:" + "2" * 64,
            },
        },
    )

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        async def ensure_dev_webspace(self, source_webspace_id, **kwargs):  # noqa: ARG002
            calls.append("ensure")
            return {
                "dev_webspace_id": "desktop-dev",
                "runtime": {"ok": True, "webspace_id": "desktop-dev"},
            }

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService",
        FakeWorkbench,
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: None,
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "webspace_id": "desktop",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "completed",
            "last_result": {
                "changed_paths": [
                    "scenarios/recipes/scenario.yaml",
                    "scenarios/recipes/webui.json",
                ]
            },
            "links": {"development_ticket_id": "dticket.demo"},
            "implementation_brief": json.dumps(
                {
                    "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                    "ticket_id": "dticket.demo",
                    "policy": {"publication_required": True},
                }
            ),
        }
    )

    assert calls == ["checkpoint"]
    assert saved[-1]["completion_readiness"]["ok"] is True
    assert saved[-1]["completion_readiness"]["skills"] == []
    assert (
        saved[-1]["completion_readiness"]["materialization"]["skipped"]
        == "awaiting_governed_trial"
    )


def test_dev_ticket_repair_defaults_to_aprobation_trial() -> None:
    assert BuilderAutomationService._session_requires_aprobation_trial(
        {
            "links": {"development_ticket_id": "dticket.1"},
            "implementation_brief": json.dumps(
                {
                    "execution_mode": "surgical_dev_ticket_repair",
                    "policy": {},
                }
            ),
        }
    )
    assert not BuilderAutomationService._session_requires_aprobation_trial(
        {
            "links": {"development_ticket_id": "dticket.1"},
            "implementation_brief": json.dumps(
                {
                    "execution_mode": "surgical_dev_ticket_repair",
                    "policy": {"publication_required": False},
                }
            ),
        }
    )


@pytest.mark.parametrize("delivery_status", ["checkpoint", "activating"])
def test_governed_aprobation_trial_binds_candidate_and_changelog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delivery_status: str,
) -> None:
    from adaos.sdk.builder import automation as automation_sdk
    from adaos.sdk.builder import lifecycle

    service = _service(tmp_path)
    checkpoint = {
        "generation": 4,
        "delivery": {
            "status": delivery_status,
            "package_digest": "sha256:" + "1" * 64,
        },
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(describe=lambda *_: checkpoint),
    )
    monkeypatch.setattr(
        lifecycle,
        "prepare_trial",
        lambda *args, **kwargs: {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate.demo",
                "package_digest": "sha256:" + "2" * 64,
                "release_digest": "sha256:" + "3" * 64,
            },
            "release": {"version": "0.2.0"},
            "trial_workspace": "trials/candidate.demo",
            "trial_activation": {
                "status": "active",
                "runtime_binding": {
                    "kind": "isolated_trial_workspace",
                    "authority": "immutable_candidate",
                    "path": "trials/candidate.demo",
                },
            },
            "workflow": {
                "generation": 6,
                "delivery": {
                    "status": "trial",
                    "candidate_id": "candidate.demo",
                    "package_digest": "sha256:" + "2" * 64,
                    "release_digest": "sha256:" + "3" * 64,
                    "version": "0.2.0",
                },
            },
        },
    )
    monkeypatch.setattr(
        automation_sdk,
        "_sealed_trial_verification_evidence_for_task",
        lambda *_args, **_kwargs: {
            "ok": True,
            "source_commit": "a" * 40,
            "regression_evidence": ["suite:checkpoint:test-report"],
            "access_matrix_evidence": ["suite:access-matrix:application"],
            "pending_action_evidence": ["suite:pending-action:behavior"],
            "audit_evidence": ["provenance:task.demo"],
            "disclosure_evidence": ["suite:external-effects:manifest"],
            "redaction_evidence": ["suite:redaction:behavior"],
        },
    )

    receipt = service._ensure_governed_aprobation_trial(
        {
            "object_type": "skill",
            "object_id": "demo_metrics_skill",
            "current_task_id": "task.demo",
            "webspace_id": "desktop",
            "links": {
                "development_ticket_id": "dticket.1",
                "development_ticket_ids": ["dticket.1", "dticket.2"],
            },
            "implementation_brief": json.dumps(
                {
                    "summary": "Improve Demo Metrics",
                    "issues": [
                        {"summary": "Rename the Metrics table."},
                        {"summary": "Move Refresh before Create."},
                    ],
                }
            ),
        },
        {},
    )

    assert receipt["trial"]["status"] == "trial"
    assert receipt["trial"]["candidate_id"] == "candidate.demo"
    assert receipt["trial"]["version"] == "0.2.0"
    assert receipt["audience"] == "beta"
    assert receipt["mode"] == "immutable_candidate_trial_workspace"
    assert receipt["changelog"]["ticket_ids"] == ["dticket.1", "dticket.2"]
    assert receipt["changelog"]["changes"] == [
        "Rename the Metrics table.",
        "Move Refresh before Create.",
    ]
    assert receipt["component_update"]["stage"] == "beta"
    assert receipt["component_update"]["version"] == "0.2.0"


def test_governed_aprobation_trial_forwards_only_exact_bound_permission_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import automation as automation_sdk
    from adaos.sdk.builder import lifecycle

    service = _service(tmp_path)
    package_digest = "sha256:" + "1" * 64
    decision = {
        "approved": True,
        "actor": "user:owner",
        "actor_type": "user",
        "approval_id": "pending-action:pa.1",
        "task_id": "task.demo",
        "package_digest": package_digest,
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_: {
                "generation": 4,
                "delivery": {
                    "status": "checkpoint",
                    "package_digest": package_digest,
                },
            }
        ),
    )
    observed: dict = {}

    def prepare_trial(*_args, **kwargs):
        observed.update(kwargs)
        return {
            "ok": True,
            "candidate": {
                "candidate_id": "candidate.demo",
                "package_digest": "sha256:" + "2" * 64,
                "release_digest": "sha256:" + "3" * 64,
            },
            "release": {"version": "0.2.0"},
            "trial_workspace": "trials/candidate.demo",
            "trial_activation": {
                "status": "active",
                "runtime_binding": {
                    "kind": "isolated_trial_workspace",
                    "authority": "immutable_candidate",
                    "path": "trials/candidate.demo",
                },
            },
            "workflow": {
                "generation": 6,
                "delivery": {
                    "status": "trial",
                    "candidate_id": "candidate.demo",
                    "package_digest": "sha256:" + "2" * 64,
                    "release_digest": "sha256:" + "3" * 64,
                },
            },
        }

    monkeypatch.setattr(lifecycle, "prepare_trial", prepare_trial)
    verification_evidence = {
        "ok": True,
        "source_commit": "a" * 40,
        "regression_evidence": ["suite:checkpoint:test-report"],
        "access_matrix_evidence": ["suite:access-matrix:application"],
        "pending_action_evidence": ["suite:pending-action:behavior"],
        "audit_evidence": ["provenance:task.demo"],
        "disclosure_evidence": ["suite:external-effects:manifest"],
        "redaction_evidence": ["suite:redaction:behavior"],
    }
    monkeypatch.setattr(
        automation_sdk,
        "_sealed_trial_verification_evidence_for_task",
        lambda *_args, **_kwargs: verification_evidence,
    )

    service._ensure_governed_aprobation_trial(
        {
            "object_type": "scenario",
            "object_id": "demo",
            "current_task_id": "task.demo",
            "webspace_id": "desktop",
            "trial_permission_decision": decision,
        },
        {},
        record_update=False,
    )

    assert observed["permission_decision"] == decision
    assert observed["verification_evidence"] == verification_evidence


@pytest.mark.parametrize("candidate_version", ["0.1.76", None])
def test_existing_trial_uses_project_version_when_delivery_omits_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidate_version: str | None,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_: {
                "generation": 7,
                "delivery": {
                    "status": "trial",
                    "candidate_id": "candidate.demo",
                    "package_digest": "sha256:" + "2" * 64,
                    "release_digest": "sha256:" + "3" * 64,
                },
            }
        ),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_project_version",
        lambda self, object_type, object_id: "0.11.4",
    )
    from adaos.sdk.developer import projects

    monkeypatch.setattr(
        projects,
        "get_candidate",
        lambda candidate_id: {
            "candidate": {"candidate_id": candidate_id, "version": candidate_version},
            "trial_activation": {
                "status": "active",
                "runtime_binding": {
                    "kind": "isolated_trial_workspace",
                    "authority": "immutable_candidate",
                    "path": f"trials/{candidate_id}",
                },
            },
        },
    )

    receipt = service._ensure_governed_aprobation_trial(
        {
            "object_type": "scenario",
            "object_id": "taiga_ui_demo_scenario",
            "current_task_id": "task.demo",
            "webspace_id": "desktop",
            "links": {"development_ticket_id": "dticket.1"},
            "implementation_brief": json.dumps({"summary": "Improve Demo Metrics"}),
        },
        {},
        record_update=False,
    )

    assert receipt["trial"]["version"] == (candidate_version or "0.11.4")


def test_existing_trial_reconciles_missing_derived_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.developer import projects

    service = _service(tmp_path)
    candidate_id = "candidate.demo"
    trial_workspace = (tmp_path / "trials" / candidate_id).resolve()
    workflow = {
        "generation": 7,
        "delivery": {
            "status": "trial",
            "candidate_id": candidate_id,
            "package_digest": "sha256:" + "2" * 64,
            "release_digest": "sha256:" + "3" * 64,
            "version": "0.2.0",
        },
    }
    activation = {
        "status": "active",
        "candidate_ref": {"candidate_id": candidate_id},
        "runtime_binding": {
            "kind": "isolated_trial_workspace",
            "authority": "immutable_candidate",
            "path": str(trial_workspace),
        },
    }
    reconciliations: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(describe=lambda *_: workflow),
    )
    monkeypatch.setattr(
        projects,
        "get_candidate",
        lambda value: {
            "candidate": {"candidate_id": value},
            "trial_workspace": str(trial_workspace),
            "trial_activation": activation,
        },
    )

    def reconcile(value: str) -> dict:
        reconciliations.append(value)
        lock = trial_workspace / ".adaos" / "workspace.lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text("{}\n", encoding="utf-8")
        return {"ok": True, "trial_activation": activation}

    monkeypatch.setattr(projects, "reconcile_candidate_trial", reconcile)

    receipt = service._ensure_governed_aprobation_trial(
        {
            "object_type": "scenario",
            "object_id": "demo",
            "current_task_id": "task.demo",
            "webspace_id": "desktop",
            "links": {"development_ticket_id": "dticket.1"},
            "implementation_brief": json.dumps({"summary": "Improve Demo"}),
        },
        {},
        record_update=False,
    )

    assert reconciliations == [candidate_id]
    assert receipt["trial"]["trial_workspace"] == str(trial_workspace)
    assert (trial_workspace / ".adaos" / "workspace.lock.json").is_file()


def test_project_trial_idempotency_includes_composition_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.developer import compositions

    monkeypatch.setattr(
        compositions,
        "get",
        lambda project_id: {
            "id": project_id,
            "manifest_digest": "sha256:" + "a" * 64,
        },
    )

    key = BuilderAutomationService._aprobation_trial_idempotency_key(
        task_id="task.demo",
        package_digest="sha256:" + "b" * 64,
        publication_project_ref="project:demo_suite",
        checkpoint_epoch="2026-09-02T12:00:00+00:00",
    )

    assert key.startswith("dev-ticket-trial:task.demo:bbbbbbbbbbbbbbbbbbbbbbbb:epoch:")
    assert key.endswith(":project:aaaaaaaaaaaaaaaaaaaaaaaa")

    approved = BuilderAutomationService._aprobation_trial_idempotency_key(
        task_id="task.demo",
        package_digest="sha256:" + "b" * 64,
        publication_project_ref="project:demo_suite",
        checkpoint_epoch="2026-09-02T12:00:00+00:00",
        permission_decision={
            "approved": True,
            "actor": "user:owner",
            "actor_type": "user",
            "approval_id": "pending-action:pa.1",
            "task_id": "task.demo",
            "package_digest": "sha256:" + "b" * 64,
        },
        verification_evidence={
            "ok": True,
            "source_commit": "a" * 40,
            "regression_evidence": ["suite:checkpoint:test-report"],
        },
    )

    assert approved != key
    assert ":p:" in approved
    assert len(approved + ":failure") <= 160
    assert approved.endswith(":project:aaaaaaaaaaaaaaaaaaaaaaaa")

    changed_evidence = BuilderAutomationService._aprobation_trial_idempotency_key(
        task_id="task.demo",
        package_digest="sha256:" + "b" * 64,
        publication_project_ref="project:demo_suite",
        checkpoint_epoch="2026-09-02T12:00:00+00:00",
        permission_decision={
            "approved": True,
            "actor": "user:owner",
            "actor_type": "user",
            "approval_id": "pending-action:pa.1",
            "task_id": "task.demo",
            "package_digest": "sha256:" + "b" * 64,
        },
        verification_evidence={
            "ok": True,
            "source_commit": "c" * 40,
            "regression_evidence": ["suite:checkpoint:test-report"],
        },
    )
    assert changed_evidence != approved


def test_published_component_update_refreshes_stable_runtime_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import applications

    service = _service(tmp_path)
    refreshes: list[str] = []
    monkeypatch.setattr(
        applications,
        "refresh_placement",
        lambda webspace_id: refreshes.append(webspace_id)
        or {"ok": True, "materialization": {"ready": True}},
    )

    result = service._refresh_component_update_projection(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
        },
        {
            "mode": "immutable_candidate_trial_workspace",
            "webspace_id": "desktop",
            "trial": {"status": "published", "decision": "accept"},
        },
    )

    assert result is not None and result["ok"] is True
    assert result["recovered"] is False
    assert result["attempts"] == [
        {"attempt": 1, "ok": True, "error": None, "request_id": None}
    ]
    assert result["stage"] == "stable"
    assert refreshes == ["desktop"]


def test_pending_component_update_refreshes_production_trial_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import applications

    service = _service(tmp_path)
    refreshes: list[str] = []
    monkeypatch.setattr(
        applications,
        "refresh_placement",
        lambda webspace_id: refreshes.append(webspace_id)
        or {
            "ok": True,
            "request_id": "trial-production.1",
            "materialization": {"ready": True},
        },
    )

    result = service._refresh_component_update_projection(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
        },
        {
            "mode": "immutable_candidate_trial_workspace",
            "trial": {"status": "trial", "candidate_id": "candidate.recipes"},
        },
    )

    assert result is not None and result["ok"] is True
    assert result["stage"] == "beta"
    assert result["candidate_id"] == "candidate.recipes"
    assert refreshes == ["desktop"]


def test_component_update_notice_retries_transient_webspace_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import applications

    service = _service(tmp_path)
    rebuilds: list[dict[str, object]] = []
    sleeps: list[float] = []
    projections = iter(
        [
            {
                "ok": False,
                "error": "webspace_rebuild_failed",
                "request_id": "rebuild.first",
                "materialization": {"ready": False},
            },
            {
                "ok": True,
                "request_id": "rebuild.second",
                "materialization": {"ready": True},
            },
        ]
    )
    monkeypatch.setattr(
        applications,
        "refresh_placement",
        lambda webspace_id: rebuilds.append(webspace_id) or next(projections),
    )
    monkeypatch.setattr("adaos.services.builder.automation.time.sleep", sleeps.append)

    result = service._refresh_component_update_projection(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
        },
        {
            "mode": "immutable_candidate_trial_workspace",
            "webspace_id": "desktop",
            "trial": {"status": "published", "decision": "accept"},
        },
    )

    assert result is not None and result["ok"] is True
    assert result["recovered"] is True
    assert result["attempts"] == [
        {
            "attempt": 1,
            "ok": False,
            "error": "webspace_rebuild_failed",
            "request_id": "rebuild.first",
        },
        {
            "attempt": 2,
            "ok": True,
            "error": None,
            "request_id": "rebuild.second",
        },
    ]
    assert len(rebuilds) == 2
    assert sleeps == [1.0]


def test_component_update_notice_defers_exhausted_transient_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import applications

    service = _service(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(
        applications,
        "refresh_placement",
        lambda webspace_id: {
            "ok": False,
            "error": "webspace_rebuild_failed",
            "request_id": "rebuild.deferred",
            "materialization": {"ready": False},
        },
    )
    monkeypatch.setattr("adaos.services.builder.automation.time.sleep", sleeps.append)

    result = service._refresh_component_update_projection(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
        },
        {
            "mode": "immutable_candidate_trial_workspace",
            "webspace_id": "desktop",
            "trial": {"status": "published", "decision": "accept"},
        },
    )

    assert result is not None and result["ok"] is False
    assert result["retryable"] is True
    assert result["error"] == "webspace_rebuild_failed"
    assert len(result["attempts"]) == 3
    assert sleeps == [1.0, 1.0]


def test_component_update_notice_defers_live_room_owner_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import applications

    service = _service(tmp_path)
    sleeps: list[float] = []
    monkeypatch.setattr(
        applications,
        "refresh_placement",
        lambda webspace_id: (_ for _ in ()).throw(
            RuntimeError("sync_get_ydoc_live_room_requires_owner_handoff")
        ),
    )
    monkeypatch.setattr("adaos.services.builder.automation.time.sleep", sleeps.append)

    result = service._refresh_component_update_projection(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
        },
        {
            "mode": "immutable_candidate_trial_workspace",
            "webspace_id": "desktop",
            "trial": {"status": "published", "decision": "accept"},
        },
    )

    assert result is not None and result["ok"] is False
    assert result["retryable"] is True
    assert result["error"] == "sync_get_ydoc_live_room_requires_owner_handoff"
    assert len(result["attempts"]) == 3
    assert sleeps == [1.0, 1.0]


def test_completed_session_reconciles_retryable_component_update_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.demo_metrics_skill",
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "status": "completed",
        "current_task_id": "task.demo",
        "links": {"development_ticket_id": "dticket.1"},
        "implementation_brief": json.dumps(
            {
                "execution_mode": "surgical_dev_ticket_repair",
                "policy": {"publication_required": True},
            }
        ),
        "completion_readiness": {
            "ok": True,
            "aprobation": {
                "ok": True,
                "mode": "immutable_candidate_trial_workspace",
                "webspace_id": "desktop",
                "activation": {
                    "status": "active",
                    "runtime_binding": {
                        "kind": "isolated_trial_workspace",
                        "authority": "immutable_candidate",
                        "path": "trials/candidate.demo",
                    },
                },
                "trial": {
                    "status": "trial",
                    "candidate_id": "candidate.demo",
                    "candidate_digest": "sha256:" + "2" * 64,
                    "version": "0.2.0",
                },
                "component_update_projection": {
                    "ok": False,
                    "retryable": True,
                    "error": "webspace_rebuild_failed",
                },
            },
        },
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_record_component_update",
        lambda self, current, aprobation: {
            "notice_id": "cupdate.demo",
            "stage": "beta",
        },
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_refresh_component_update_projection",
        lambda self, current, aprobation: {
            "ok": True,
            "materialization": {"ready": True},
        },
    )

    reconciled = service._reconcile_required_aprobation(session)

    aprobation = reconciled["completion_readiness"]["aprobation"]
    assert aprobation["component_update"]["notice_id"] == "cupdate.demo"
    assert aprobation["component_update_projection"]["ok"] is True
    persisted = service.get_session("skill", "demo_metrics_skill")
    assert (
        persisted["completion_readiness"]["aprobation"]["component_update_projection"][
            "ok"
        ]
        is True
    )


def test_completed_session_reconciles_null_publication_gate_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    resolved = [{"ticket_id": "dticket.gate", "status": "resolved"}]
    calls: list[str] = []
    session = {
        "object_type": "scenario",
        "object_id": "automation_manager",
        "status": "completed",
        "current_task_id": "task.demo",
        "links": {"development_ticket_id": "dticket.demo"},
        "implementation_brief": json.dumps(
            {
                "execution_mode": "surgical_dev_ticket_repair",
                "policy": {"publication_required": True},
            }
        ),
        "completion_readiness": {
            "ok": True,
            "resolved_publication_gate_failures": None,
            "aprobation": {
                "ok": True,
                "mode": "immutable_candidate_trial_workspace",
                "activation": {
                    "status": "active",
                    "runtime_binding": {
                        "kind": "isolated_trial_workspace",
                        "authority": "immutable_candidate",
                        "path": "trials/candidate.demo",
                    },
                },
                "trial": {
                    "status": "trial",
                    "candidate_id": "candidate.demo",
                    "candidate_digest": "sha256:" + "2" * 64,
                },
                "component_update_projection": {"ok": True},
            },
        },
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_resolve_publication_gate_findings_for_trial",
        lambda self, current, readiness: calls.append(current["object_id"])
        or resolved,
    )

    reconciled = service._reconcile_required_aprobation(session)

    assert calls == ["automation_manager"]
    assert (
        reconciled["completion_readiness"]["resolved_publication_gate_failures"]
        == resolved
    )
    persisted = service.get_session("scenario", "automation_manager")
    assert persisted["completion_readiness"]["resolved_publication_gate_failures"] == resolved


@pytest.mark.parametrize(
    ("expected_candidate_id", "expected_candidate_digest", "message"),
    [
        (
            "candidate.previous",
            "sha256:" + "2" * 64,
            "candidate changed",
        ),
        (
            "candidate.current",
            "sha256:" + "9" * 64,
            "candidate digest changed",
        ),
    ],
)
def test_aprobation_decision_rejects_stale_reviewed_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    expected_candidate_id: str,
    expected_candidate_digest: str,
    message: str,
) -> None:
    from adaos.sdk.builder import lifecycle

    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.skill.demo_metrics_skill",
            "object_type": "skill",
            "object_id": "demo_metrics_skill",
            "status": "completed",
            "completion_readiness": {
                "ok": True,
                "aprobation": {
                    "ok": True,
                    "trial": {
                        "status": "trial",
                        "candidate_id": "candidate.current",
                        "candidate_digest": "sha256:" + "2" * 64,
                    },
                },
            },
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        lifecycle,
        "decide_trial",
        lambda *args, **kwargs: pytest.fail(
            "stale decisions must have no side effects"
        ),
    )

    with pytest.raises(ValueError, match=message):
        service.decide_aprobation(
            object_type="skill",
            object_id="demo_metrics_skill",
            decision="accept",
            actor="user:owner",
            expected_candidate_id=expected_candidate_id,
            expected_candidate_digest=expected_candidate_digest,
        )

    persisted = service.get_session("skill", "demo_metrics_skill")
    assert persisted["completion_readiness"]["aprobation"]["trial"]["status"] == "trial"


def test_aprobation_decision_recovers_canonical_trial_without_dev_ticket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import lifecycle

    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.scenario.mail_reader",
            "object_type": "scenario",
            "object_id": "mail_reader",
            "status": "completed",
            "completion_readiness": {"ok": True},
        }
    )
    receipt = {
        "ok": True,
        "mode": "immutable_candidate_trial_workspace",
        "trial": {
            "status": "trial",
            "candidate_id": "candidate.mail-reader",
            "candidate_digest": "sha256:" + "2" * 64,
            "release_digest": "sha256:" + "3" * 64,
            "version": "0.1.0",
        },
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_governed_aprobation_trial",
        lambda self, session, current, record_update=True: dict(receipt),
    )
    monkeypatch.setattr(
        lifecycle,
        "decide_trial",
        lambda *args, **kwargs: pytest.fail(
            "the recovered receipt must still enforce the reviewed digest"
        ),
    )

    with pytest.raises(ValueError, match="candidate digest changed"):
        service.decide_aprobation(
            object_type="scenario",
            object_id="mail_reader",
            decision="accept",
            actor="user:owner",
            expected_candidate_id="candidate.mail-reader",
            expected_candidate_digest="sha256:" + "9" * 64,
        )

    persisted = service.get_session("scenario", "mail_reader")
    assert persisted["completion_readiness"]["aprobation"] == receipt


@pytest.mark.parametrize("decision", ["accept", "accept_result"])
def test_accepting_aprobation_publishes_and_closes_resolved_ticket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    from adaos.sdk.builder import lifecycle
    from adaos.services.development_tickets import DevelopmentTicketService

    service = _service(tmp_path)
    tickets = DevelopmentTicketService(state_dir=service.state_dir)
    signal = tickets.capture_signal(
        kind="development_request",
        summary="Improve Demo Metrics",
        target_scope={"type": "skill", "id": "demo_metrics_skill", "source": "dev"},
        source="client_feedback",
        owner_area="skill",
    )["signal"]
    ticket = tickets.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        status="accepted",
        owner_area="skill",
    )["ticket"]
    tickets.record_resolution(
        ticket["ticket_id"],
        actor="builder.automation",
        evidence_refs=[{"type": "test", "id": "demo-focused", "status": "passed"}],
        resolved_by_overlay="candidate.demo",
    )
    gate_failure = tickets.report_publication_gate_failure(
        component_type="skill",
        component_id="demo_metrics_skill",
        gate="activation",
        error="runtime health check failed",
        related_ticket_ids=[ticket["ticket_id"]],
        candidate_id="candidate.demo",
    )["ticket"]
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.demo_metrics_skill",
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "status": "completed",
        "links": {"development_ticket_id": ticket["ticket_id"]},
        "completion_readiness": {
            "ok": True,
            "aprobation": {
                "ok": True,
                "trial": {
                    "status": "trial",
                    "candidate_id": "candidate.demo",
                    "candidate_digest": "sha256:" + "2" * 64,
                    "release_digest": "sha256:" + "3" * 64,
                    "version": "0.2.0",
                },
            },
        },
        "created_at": "2026-09-01T10:00:00+00:00",
        "updated_at": "2026-09-01T10:00:00+00:00",
    }
    service._save_session(session)
    calls: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        lifecycle,
        "decide_trial",
        lambda *args, **kwargs: {"ok": True, "accepted": True},
    )
    monkeypatch.setattr(
        lifecycle,
        "publish_candidate",
        lambda *args, **kwargs: calls.append("publish")
        or {"ok": True, "version": "0.2.0"},
    )
    original_project = service._project_aprobation_state
    monkeypatch.setattr(
        BuilderAutomationService,
        "_project_aprobation_state",
        lambda self, current, aprobation: calls.append("project")
        or original_project(current, aprobation),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_: (
                {
                    "delivery": {
                        "status": "published",
                        "candidate_id": "candidate.demo",
                        "release": "demo_metrics_skill@0.2.0",
                        "release_digest": "sha256:" + "3" * 64,
                    },
                    "publication": {
                        "status": "published",
                        "version": "0.2.0",
                        "release_record": {"candidate_id": "candidate.demo"},
                    },
                }
                if "publish" in calls
                else {
                    "delivery": {
                        "status": "trial",
                        "candidate_id": "candidate.demo",
                    },
                    "publication": {"status": "not_started"},
                }
            ),
        ),
    )

    result = service.decide_aprobation(
        object_type="skill",
        object_id="demo_metrics_skill",
        decision=decision,
        actor="user:owner",
    )

    if decision == "accept_result":
        assert result["status"] == "reviewed" and not result["workspace_committed"]
        assert calls == []
        assert tickets.get_ticket(ticket["ticket_id"])["status"] != "closed"
        assert service.get_session("skill", "demo_metrics_skill")["completion_readiness"]["aprobation"]["trial"]["status"] == "reviewed"
        return
    assert result["decision"] == "accept"
    assert calls == ["publish", "project"]
    assert result["tickets"][0]["status"] == "closed"
    assert (
        result["closed_publication_gate_failures"][0]["ticket_id"]
        == gate_failure["ticket_id"]
    )
    assert result["closed_publication_gate_failures"][0]["status"] == "closed"
    assert tickets.get_ticket(ticket["ticket_id"])["verification"]["kind"] == "verified"
    persisted = service.get_session("skill", "demo_metrics_skill")
    assert (
        persisted["completion_readiness"]["aprobation"]["trial"]["status"]
        == "published"
    )


def test_accepting_aprobation_resumes_an_already_accepted_unknown_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import lifecycle

    service = _service(tmp_path)
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.skill.demo_metrics_skill",
            "object_type": "skill",
            "object_id": "demo_metrics_skill",
            "status": "completed",
            "completion_readiness": {
                "ok": True,
                "aprobation": {
                    "ok": True,
                    "trial": {
                        "status": "publication_unknown",
                        "candidate_id": "candidate.demo",
                        "candidate_digest": "sha256:" + "2" * 64,
                        "release_digest": "sha256:" + "3" * 64,
                        "version": "0.2.0",
                    },
                },
            },
        }
    )
    calls: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        lifecycle,
        "decide_trial",
        lambda *args, **kwargs: pytest.fail("accepted trial must not be decided twice"),
    )
    monkeypatch.setattr(
        lifecycle,
        "publish_candidate",
        lambda *args, **kwargs: calls.append("publish")
        or {"ok": True, "version": "0.2.0"},
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_project_aprobation_state",
        lambda self, current, aprobation: (
            dict(current),
            {**dict(aprobation), "component_update": {"notice_id": "update.demo"}},
            {"ok": True},
        ),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_: (
                {
                    "governed": {"state": "published"},
                    "delivery": {
                        "status": "published",
                        "candidate_id": "candidate.demo",
                        "release": "demo_metrics_skill@0.2.0",
                        "release_digest": "sha256:" + "3" * 64,
                    },
                    "publication": {
                        "status": "published",
                        "version": "0.2.0",
                        "release_record": {"candidate_id": "candidate.demo"},
                    },
                }
                if calls
                else {
                    "governed": {"state": "reconciliation_required"},
                    "delivery": {
                        "status": "unknown",
                        "candidate_id": "candidate.demo",
                        "decision_observations": [{"status": "accepted"}],
                    },
                    "publication": {"status": "unknown"},
                }
            ),
        ),
    )

    result = service.decide_aprobation(
        object_type="skill",
        object_id="demo_metrics_skill",
        decision="accept",
        actor="user:owner",
    )

    assert calls == ["publish"]
    assert result["decision_result"]["duplicate"] is True
    assert result["publication"]["ok"] is True


def test_accepting_aprobation_does_not_close_for_stale_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import lifecycle
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.development_tickets import DevelopmentTicketService

    service = _service(tmp_path)
    tickets = DevelopmentTicketService(state_dir=service.state_dir)
    signal = tickets.capture_signal(
        kind="development_request",
        summary="Improve Demo Metrics",
        target_scope={"type": "skill", "id": "demo_metrics_skill", "source": "dev"},
        source="client_feedback",
        owner_area="skill",
    )["signal"]
    ticket = tickets.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        status="accepted",
        owner_area="skill",
    )["ticket"]
    tickets.record_resolution(
        ticket["ticket_id"],
        actor="builder.automation",
        evidence_refs=[{"type": "test", "id": "demo-focused", "status": "passed"}],
        resolved_by_overlay="candidate.current",
    )
    service._save_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.skill.demo_metrics_skill",
            "object_type": "skill",
            "object_id": "demo_metrics_skill",
            "status": "completed",
            "links": {"development_ticket_id": ticket["ticket_id"]},
            "completion_readiness": {
                "ok": True,
                "aprobation": {
                    "ok": True,
                    "trial": {
                        "status": "trial",
                        "candidate_id": "candidate.current",
                        "candidate_digest": "sha256:" + "2" * 64,
                    },
                },
            },
        }
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        lifecycle,
        "decide_trial",
        lambda *args, **kwargs: {"ok": True, "accepted": True},
    )
    monkeypatch.setattr(
        lifecycle,
        "publish_candidate",
        lambda *args, **kwargs: {"ok": True, "status": "published"},
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_: {
                "delivery": {
                    "status": "accepted",
                    "candidate_id": "candidate.current",
                },
                "publication": {
                    "status": "published",
                    "release_record": {"candidate_id": "candidate.previous"},
                },
            }
        ),
    )

    with pytest.raises(RuntimeError, match="did not durably publish"):
        service.decide_aprobation(
            object_type="skill",
            object_id="demo_metrics_skill",
            decision="accept",
            actor="user:owner",
        )

    assert tickets.get_ticket(ticket["ticket_id"])["status"] == "resolved"
    failures = tickets.list_tickets(
        kind="runtime_failure",
        component_ref="skill:demo_metrics_skill",
    )
    assert len(failures) == 1
    assert failures[0]["status"] == "accepted"
    persisted = service.get_session("skill", "demo_metrics_skill")
    failed_trial = persisted["completion_readiness"]["aprobation"]["trial"]
    assert failed_trial["status"] == "publication_failed"
    assert failed_trial["failure"]["ticket_id"] == failures[0]["ticket_id"]
    notices = ComponentUpdateService(state_dir=service.state_dir).list_notices(
        component_type="skill",
        component_id="demo_metrics_skill",
    )
    assert notices[0]["stage"] == "beta"
    assert notices[0]["review_state"] == "publication_failed"


def test_revising_aprobation_rolls_back_and_reopens_ticket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.sdk.builder import lifecycle
    from adaos.services.development_feedback import DevelopmentFeedbackService
    from adaos.services.development_tickets import DevelopmentTicketService

    service = _service(tmp_path)
    tickets = DevelopmentTicketService(state_dir=service.state_dir)
    signal = tickets.capture_signal(
        kind="development_request",
        summary="Move Demo Metrics Refresh",
        target_scope={"type": "skill", "id": "demo_metrics_skill", "source": "dev"},
        source="client_feedback",
        owner_area="skill",
    )["signal"]
    ticket = tickets.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        status="accepted",
        owner_area="skill",
    )["ticket"]
    tickets._link_builder_repair(
        ticket["ticket_id"],
        {
            "repair_id": "repair.demo",
            "status": "in_progress",
            "created_at": "2026-09-01T10:00:00+00:00",
        },
        mode="autonomous",
        actor="builder.automation",
    )
    tickets.record_resolution(
        ticket["ticket_id"],
        actor="builder.automation",
        evidence_refs=[{"type": "test", "id": "demo-focused", "status": "passed"}],
        resolved_by_overlay="candidate.demo",
    )
    gate_failure = tickets.report_publication_gate_failure(
        component_type="skill",
        component_id="demo_metrics_skill",
        gate="validation",
        error="candidate failed before the revised Trial",
        related_ticket_ids=[ticket["ticket_id"]],
        candidate_id="candidate.old",
    )["ticket"]
    tickets.resolve_publication_gate_failures(
        component_type="skill",
        component_id="demo_metrics_skill",
        actor="builder.automation",
        evidence_refs=[
            {"type": "test", "id": "demo-focused", "status": "passed"},
            {
                "type": "builder_trial",
                "id": "candidate.demo",
                "status": "trial",
            },
        ],
        resolved_by_overlay="candidate.demo",
    )
    session = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.skill.demo_metrics_skill",
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "status": "completed",
        "links": {"development_ticket_id": ticket["ticket_id"]},
        "completion_readiness": {
            "ok": True,
            "aprobation": {
                "ok": True,
                "trial": {
                    "status": "trial",
                    "candidate_id": "candidate.demo",
                    "candidate_digest": "sha256:" + "2" * 64,
                },
            },
        },
        "created_at": "2026-09-01T10:00:00+00:00",
        "updated_at": "2026-09-01T10:00:00+00:00",
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        lifecycle,
        "decide_trial",
        lambda *args, **kwargs: {
            "ok": True,
            "accepted": False,
            "candidate": {
                "trials": [
                    {
                        "status": "rejected",
                        "rollback_receipt": {
                            "status": "rolled_back",
                            "mode": "isolated_workspace_detached",
                        },
                    }
                ]
            },
        },
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_: {"delivery": {"status": "rejected"}}
        ),
    )

    result = service.decide_aprobation(
        object_type="skill",
        object_id="demo_metrics_skill",
        decision="revise",
        actor="user:owner",
        reason="Refresh must stay visible on a narrow screen.",
    )

    assert result["rollback"]["status"] == "rolled_back"
    assert result["tickets"][0]["status"] == "in_progress"
    assert result["tickets"][0]["comments"][-1]["body"] == (
        "Refresh must stay visible on a narrow screen."
    )
    assert (
        result["reopened_publication_gate_failures"][0]["ticket_id"]
        == (gate_failure["ticket_id"])
    )
    assert tickets.get_ticket(gate_failure["ticket_id"])["status"] == "accepted"
    feedback = DevelopmentFeedbackService(state_dir=service.state_dir).list(
        category="result_rejected",
        target_ref="project:demo_metrics_skill",
    )
    assert len(feedback) == 1
    assert result["development_feedback"]["feedback_id"] == feedback[0]["feedback_id"]
    assert feedback[0]["classification"] == {
        "schema": "adaos.builder.rejection_qualification.v1",
        "status": "needs_qualification",
        "rejection_class": None,
        "diagnosis_confidence": 0.0,
        "route_hint": "bounded_qualification",
        "decision": "revise",
    }
    assert {item["id"] for item in feedback[0]["relation_refs"]} >= {
        "automation.skill.demo_metrics_skill",
        "candidate.demo",
        ticket["ticket_id"],
    }
    assert any(
        item.get("type") == "development_feedback"
        and item.get("id") == feedback[0]["feedback_id"]
        for item in result["tickets"][0]["evidence_refs"]
    )
    persisted = service.get_session("skill", "demo_metrics_skill")
    assert (
        persisted["completion_readiness"]["aprobation"]["development_feedback_ref"]
        == feedback[0]["feedback_id"]
    )


def test_aprobation_trial_requires_exact_isolated_activation() -> None:
    assert not BuilderAutomationService._aprobation_trial_ready(
        {
            "ok": True,
            "mode": "immutable_candidate_trial_workspace",
            "trial": {
                "status": "trial",
                "candidate_id": "candidate.demo",
                "candidate_digest": "sha256:" + "1" * 64,
            },
            "activation": {"status": "active", "runtime_binding": {}},
        }
    )
    assert BuilderAutomationService._aprobation_trial_ready(
        {
            "ok": True,
            "mode": "immutable_candidate_trial_workspace",
            "trial": {
                "status": "trial",
                "candidate_id": "candidate.demo",
                "candidate_digest": "sha256:" + "1" * 64,
            },
            "activation": {
                "status": "active",
                "runtime_binding": {
                    "kind": "isolated_trial_workspace",
                    "authority": "immutable_candidate",
                    "path": "trials/candidate.demo",
                },
            },
        }
    )
    assert not BuilderAutomationService._aprobation_trial_ready(
        {
            "ok": True,
            "mode": "immutable_candidate_trial_workspace",
            "trial": {
                "status": "trial",
                "candidate_id": "candidate.demo",
                "candidate_digest": "sha256:" + "1" * 64,
            },
            "activation": {
                "status": "active",
                "candidate_ref": {"candidate_id": "candidate.other"},
                "runtime_binding": {
                    "kind": "isolated_trial_workspace",
                    "authority": "immutable_candidate",
                    "path": "trials/candidate.demo",
                },
            },
        }
    )


def test_completed_workflow_reconciliation_backfills_aprobation_trial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []
    composition_calls: list[list[dict]] = []
    workflow = {
        "generation": 4,
        "automation": {
            "status": "completed",
            "head_task_id": "task.1",
            "completed_at": "2026-08-31T12:00:00+00:00",
        },
        "delivery": {
            "status": "checkpoint",
            "checkpoint_change_id": "change.1",
            "package_digest": "sha256:" + "1" * 64,
            "source_revision": "commit.1",
            "version": "0.1.1",
        },
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(describe=lambda *_: workflow),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )

    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_project_composition_checkpoint",
        lambda self, session, *, checkpoints: composition_calls.append(
            [dict(item) for item in checkpoints]
        )
        or {"ok": True, "version": "0.4.2"},
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_governed_aprobation_trial",
        lambda self, session, receipt, **kwargs: (
            {
                "ok": True,
                "mode": "immutable_candidate_trial_workspace",
                "trial": {
                    "status": "trial",
                    "candidate_id": "candidate.subscription",
                    "candidate_digest": "sha256:" + "2" * 64,
                },
            }
            if composition_calls
            else pytest.fail("Project checkpoint must precede Trial reconciliation")
        ),
    )

    reconciled = service._reconcile_completed_workflow(
        {
            "object_type": "skill",
            "object_id": "subscription_status_skill",
            "companion_skill_ids": ["subscription_status_skill"],
            "current_task_id": "task.1",
            "change_id": "change.1",
            "webspace_id": "desktop",
            "links": {
                "development_ticket_id": "dticket.1",
                "development_ticket_project_ref": "project:subscription_status",
            },
            "implementation_brief": json.dumps(
                {"execution_mode": "surgical_dev_ticket_repair", "policy": {}}
            ),
            "completion_readiness": {
                "vcs_checkpoints": [{"ok": True, "kind": "skill", "name": "subscription_status_skill",
                                     "commit": "commit.1", "source_revision": "commit.1",
                                     "package_digest": "sha256:" + "1" * 64}],
            },
        }
    )

    assert reconciled["completion_readiness"]["aprobation"]["ok"] is True
    assert (
        reconciled["completion_readiness"]["project_composition_checkpoint"]["version"]
        == "0.4.2"
    )
    assert saved[-1]["status"] == "completed"
    assert saved[-1]["updated_at"] != "2026-08-31T12:00:00+00:00"


def test_completed_trial_reconciliation_recovers_missing_trial_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []
    trial_calls: list[dict] = []
    candidate_id = "subscription-status-0-1-20"
    candidate_digest = "sha256:" + "2" * 64
    workflow = {
        "generation": 38,
        "automation": {
            "status": "completed",
            "head_task_id": "task.1",
            "completed_at": "2026-09-02T21:50:43+00:00",
        },
        "change": {"change_id": "change.workflow", "status": "trial"},
        "delivery": {
            "status": "trial",
            "candidate_id": candidate_id,
            "package_digest": candidate_digest,
            "release_digest": "sha256:" + "3" * 64,
            "prepared_at": "2026-09-02T21:54:42+00:00",
        },
    }
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(describe=lambda *_: workflow),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_project_composition_checkpoint",
        lambda *args, **kwargs: pytest.fail(
            "an existing Trial must not create a new Project checkpoint"
        ),
    )

    def project_trial(self, session, receipt, **kwargs):  # noqa: ARG001
        trial_calls.append({"receipt": dict(receipt), "kwargs": dict(kwargs)})
        return {
            "ok": True,
            "mode": "immutable_candidate_trial_workspace",
            "trial": {
                "status": "trial",
                "candidate_id": candidate_id,
                "candidate_digest": candidate_digest,
                "workflow_generation": 38,
            },
        }

    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_governed_aprobation_trial",
        project_trial,
    )

    session = {
            "object_type": "skill",
            "object_id": "subscription_status_skill",
            "companion_skill_ids": ["subscription_status_skill"],
            "current_task_id": "task.1",
            "change_id": "change.session",
            "webspace_id": "desktop",
            "links": {
                "development_ticket_id": "dticket.1",
                "development_ticket_project_ref": "project:subscription_status",
            },
            "implementation_brief": json.dumps(
                {"execution_mode": "surgical_dev_ticket_repair", "policy": {}}
            ),
            "completion_readiness": {
                "ok": True,
                "task_id": "task.1",
                "vcs_checkpoints": [
                    {
                        "ok": True,
                        "kind": "skill",
                        "name": "subscription_status_skill",
                        "commit": "commit.1",
                        "source_revision": "commit.1",
                        "package_digest": "sha256:" + "1" * 64,
                    }
                ],
                "project_composition_checkpoint": {"ok": True, "version": "0.1.2"},
                "aprobation": {"ok": False},
            },
        }
    reconciled = service._reconcile_completed_workflow(session)

    assert len(trial_calls) == 1
    assert trial_calls[0]["receipt"] == {"ok": False}
    assert trial_calls[0]["kwargs"] == {}
    assert reconciled["completion_readiness"]["aprobation"]["ok"] is True
    assert reconciled["completion_readiness"]["workflow_reconciliation"]["status"] == (
        "existing_trial_workspace_recovered"
    )
    assert (
        reconciled["completion_readiness"]["workflow_reconciliation"]["candidate_id"]
        == candidate_id
    )
    assert saved[-1]["status"] == "completed"

    conflicting = json.loads(json.dumps(session))
    conflicting["completion_readiness"]["aprobation"] = {
        "ok": False,
        "trial": {
            "status": "trial",
            "candidate_id": "different-candidate",
            "candidate_digest": candidate_digest,
            "workflow_generation": 38,
        },
    }
    assert service._reconcile_completed_workflow(conflicting) is None
    assert len(trial_calls) == 1

    # A transport failure after placement used to erase the local Forge receipt.
    # The canonical workflow still records both the component and the composed release.
    readiness = session["completion_readiness"]
    readiness["vcs_checkpoints"] = []
    assert service._reconcile_completed_workflow(session) is None
    workflow["change"]["member_change_ids"] = [session["change_id"]]
    workflow["history"] = [
        {"action": "checkpoint_recorded", "metadata": {
            "confirmed": True, "change_id": session["change_id"], "task_id": "task.1",
            "checkpoint_ref": "skill:subscription_status_skill", "version": "0.1.1",
            "source_revision": "commit.1", "package_digest": "sha256:" + "1" * 64}},
        {"action": "candidate_prepared", "metadata": {
            "confirmed": True, "originating_change_id": "change.workflow", "candidate_id": candidate_id,
            "release_digest": workflow["delivery"]["release_digest"], "package_digest": candidate_digest}},
    ]
    repaired = service._reconcile_completed_workflow(session)
    assert repaired["status"] == "completed"
    restored, = repaired["completion_readiness"]["vcs_checkpoints"]
    assert (restored["source_revision"], restored["package_digest"]) == ("commit.1", "sha256:" + "1" * 64)
    for row, key in [(0, "change_id"), (0, "task_id"), (0, "checkpoint_ref"),
                     (1, "originating_change_id"), (1, "candidate_id"), (1, "release_digest"), (1, "package_digest")]:
        metadata = workflow["history"][row]["metadata"]
        original = metadata[key]
        metadata[key] = "unrelated"
        assert service._reconcile_completed_workflow(session) is None
        metadata[key] = original
    assert len(trial_calls) == 2


def test_completed_automation_synchronizes_linked_dev_ticket_without_status_recursion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.services.development_tickets import DevelopmentTicketService

    service = _service(tmp_path)
    saved: list[dict] = []
    calls: list[dict] = []

    def sync(self, ticket_id, **kwargs):  # noqa: ARG001
        calls.append({"ticket_id": ticket_id, **kwargs})
        assert kwargs.get("automation_service") is None
        assert kwargs["automation_result"]["automation"]["task_id"] == "task.1"
        return {"ok": True, "synchronized": True, "resolved": True}

    monkeypatch.setattr(DevelopmentTicketService, "sync_builder_repair", sync)
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    current = service._sync_linked_development_ticket_tasks(
        {
            "object_type": "skill",
            "object_id": "subscription_status_skill",
            "status": "completed",
            "current_task_id": "task.1",
            "links": {
                "development_ticket_id": "dticket.1",
                "builder_repair_id": "repair.1",
            },
            "completion_readiness": {"ok": True, "task_id": "task.1"},
            "development_ticket_synced_task_ids": ["task.1"],
        }
    )

    assert calls[0]["repair_id"] == "repair.1"
    assert current["development_ticket_synced_task_id"] == "task.1"
    assert current["development_ticket_synced_task_ids"] == ["task.1"]
    assert (
        current["development_ticket_sync_schema"]
        == "adaos.builder.dev_ticket_task_sync.v4"
    )
    assert current["development_ticket_sync_revision"] == 3
    assert current["development_ticket_sync"]["resolved"] is True
    assert saved[-1]["development_ticket_synced_task_id"] == "task.1"


def test_completed_automation_synchronizes_every_ticket_in_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from adaos.services.development_tickets import DevelopmentTicketService

    service = _service(tmp_path)
    saved: list[dict] = []
    calls: list[tuple[str, str]] = []

    def sync(self, ticket_id, **kwargs):  # noqa: ARG001
        task_id = kwargs["automation_result"]["automation"]["task_id"]
        calls.append((ticket_id, task_id))
        return {
            "ok": True,
            "synchronized": True,
            "resolved": True,
            "ticket": {"ticket_id": ticket_id, "status": "resolved"},
        }

    monkeypatch.setattr(DevelopmentTicketService, "sync_builder_repair", sync)
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_session_for_linked_task",
        lambda self, session, task_id: (
            {
                **dict(session),
                "current_task_id": "task.1",
                "status": "completed",
                "task": {"task_id": "task.1", "status": "completed"},
            }
            if task_id == "task.1"
            else dict(session)
        ),
    )

    current = service._sync_linked_development_ticket_tasks(
        {
            "object_type": "skill",
            "object_id": "demo_metrics_skill",
            "status": "completed",
            "current_task_id": "task.2",
            "task_history": ["task.1"],
            "links": {
                "development_ticket_id": "dticket.1",
                "development_ticket_ids": ["dticket.1", "dticket.2"],
                "builder_repair_id": "repair.package",
                "builder_package_id": "bpackage.1",
            },
            "completion_readiness": {"ok": True, "task_id": "task.2"},
            "task_results": {
                "task.1": {
                    "session": {
                        "current_task_id": "task.1",
                        "status": "completed",
                    },
                    "automation": {"task_id": "task.1", "status": "completed"},
                }
            },
        }
    )

    assert calls == [
        ("dticket.1", "task.1"),
        ("dticket.2", "task.1"),
        ("dticket.1", "task.2"),
        ("dticket.2", "task.2"),
    ]
    assert current["development_ticket_sync"]["ticket_count"] == 2
    assert current["development_ticket_sync"]["resolved"] is True
    assert current["development_ticket_synced_refs"] == [
        "dticket.1:task.1",
        "dticket.1:task.2",
        "dticket.2:task.1",
        "dticket.2:task.2",
    ]
    assert saved[-1]["development_ticket_sync_revision"] == 3


def test_recovered_core_escalation_resyncs_previously_failed_task_once(tmp_path, monkeypatch):
    from adaos.services.development_tickets import DevelopmentTicketService

    service = _service(tmp_path)
    task = {"task_id": "task.recovered", "status": "completed", "result": {
        "development_escalations": [{"kind": "core_capability_request"}],
    }}
    session = {
        "object_type": "skill", "object_id": "demo", "status": "waiting_for_core",
        "current_task_id": task["task_id"], "task": task,
        "links": {"development_ticket_id": "dticket.owner", "builder_repair_id": "repair.1"},
        "development_ticket_synced_refs": ["dticket.owner:task.recovered"],
        "development_ticket_sync": {"tickets": [{"ticket_id": "dticket.owner", "core_ticket_ids": []}]},
    }
    calls = []

    def sync(_service, ticket_id, **kwargs):
        calls.append((ticket_id, kwargs["automation_result"]["session"]["task"]["status"]))
        return {"synchronized": True, "escalated": True, "ticket": {"status": "waiting_for_core"},
                "core_requests": [{"ticket": {"ticket_id": "dticket.core"}}]}

    monkeypatch.setattr(DevelopmentTicketService, "sync_builder_repair", sync)
    monkeypatch.setattr(BuilderAutomationService, "_save_session", lambda self, value: dict(value))
    for _ in range(2):
        session = service._sync_linked_development_ticket_tasks(session)
    assert calls == [("dticket.owner", "completed")]
    assert session["development_ticket_sync"]["tickets"][0]["core_ticket_ids"] == ["dticket.core"]


def test_core_escalation_stops_before_trial_and_waits_for_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []

    def sync_tasks(self, session):  # noqa: ARG001
        return {
            **dict(session),
            "development_ticket_sync": {
                "tickets": [
                    {
                        "ticket_id": "dticket.project",
                        "status": "waiting_for_core",
                        "escalated": True,
                        "core_ticket_ids": ["dticket.core"],
                    }
                ]
            },
        }

    def save_session(self, value, **kwargs):  # noqa: ARG001
        saved.append(dict(value))
        return dict(value)

    monkeypatch.setattr(
        BuilderAutomationService,
        "_sync_linked_development_ticket_tasks",
        sync_tasks,
    )
    monkeypatch.setattr(BuilderAutomationService, "_save_session", save_session)

    current = service._wait_for_core_capability(
        {
            "session_id": "automation.skill.demo_metrics_skill",
            "object_type": "skill",
            "object_id": "demo_metrics_skill",
            "current_task_id": "task.core-gap",
            "status": "commit_ready",
            "finalizing_task_id": "task.core-gap",
        },
        development_escalations=[
            {
                "kind": "core_capability_request",
                "component_ref": "core:sdk.subscription",
            }
        ],
    )

    assert current["status"] == "waiting_for_core"
    assert current["completion_readiness"]["publishable"] is False
    assert current["completion_readiness"]["core_ticket_ids"] == ["dticket.core"]
    assert "finalizing_task_id" not in current
    assert saved[-1]["status"] == "waiting_for_core"


def test_failed_worker_synchronizes_linked_dev_ticket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    synced: list[dict] = []
    gate_reports: list[dict] = []
    failed = {
        "session_id": "automation.skill.demo_metrics_skill",
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "status": "failed",
        "current_task_id": "task.failed",
        "last_failure": {
            "message": (
                "Generated project validation failed: "
                "skills/demo_metrics_skill/skill.yaml: data_routes.budget_missing"
            )
        },
        "links": {
            "development_ticket_id": "dticket.failed",
            "builder_repair_id": "repair.failed",
        },
    }

    class FailingWorker:
        def run_once(self, *, task_id=None):  # noqa: ARG002
            return {"ok": False, "status": "failed"}

    class FakeWorkflow:
        def transition(self, *args, **kwargs):  # noqa: ARG002
            return {"ok": True}

    service.worker_factory = FailingWorker
    monkeypatch.setattr(
        BuilderAutomationService,
        "_find_session_by_id",
        lambda self, session_id: dict(failed),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, session: dict(failed),
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_save_session", lambda self, value: None
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_sync_linked_development_ticket_tasks",
        lambda self, value: synced.append(dict(value)) or dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_report_publication_gate_failure",
        lambda self, session, **kwargs: (
            gate_reports.append(dict(kwargs))
            or {
                "ticket": {"ticket_id": "dticket.validation"},
                "ticket_duplicate": False,
            }
        ),
    )

    service._run_worker(failed["session_id"])

    assert len(synced) == 1
    assert synced[0]["status"] == "failed"
    assert synced[0]["current_task_id"] == "task.failed"
    assert synced[0]["completion_readiness"]["publication_gate_failure"] == {
        "ticket_id": "dticket.validation",
        "duplicate": False,
        "gate": "validation",
    }
    assert gate_reports[0]["gate"] == "validation"


@pytest.mark.parametrize("status", ["cancelled", "expired"])
def test_terminal_worker_releases_workflow_without_publication_failure(
    tmp_path, monkeypatch, status
):
    service = _service(tmp_path)
    session = {
        "session_id": "automation.skill.demo_metrics_skill",
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "status": status,
        "current_task_id": "task.stopped",
    }
    transitions, synced = [], []

    class Worker:
        def run_once(self, **kwargs):
            return {"ok": False, "status": status}

    class Workflow:
        def transition(self, *args, **kwargs):
            transitions.append((args, kwargs))

    service.worker_factory = Worker
    monkeypatch.setattr(
        BuilderAutomationService, "_find_session_by_id", lambda *a: dict(session)
    )
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda *a: dict(session)
    )
    monkeypatch.setattr(BuilderAutomationService, "_save_session", lambda *a: None)
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda *a: Workflow())
    monkeypatch.setattr(
        BuilderAutomationService,
        "_capture_worker_publication_gate_failure",
        lambda *a: pytest.fail("Cancellation is not a publication defect"),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_sync_linked_development_ticket_tasks",
        lambda self, value: synced.append(value) or value,
    )
    service._run_worker(session["session_id"])
    assert len(transitions) == 1
    assert transitions[0][0][-1] == "automation_failed"
    assert transitions[0][1]["metadata"]["terminal_status"] == status
    assert synced[0]["status"] == status


def test_worker_crash_fails_factory_task_and_synchronizes_ticket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    failed_reports: list[dict] = []
    synced: list[dict] = []
    session = {
        "session_id": "automation.skill.demo_metrics_skill",
        "object_type": "skill",
        "object_id": "demo_metrics_skill",
        "status": "failed",
        "current_task_id": "task.crashed",
        "last_failure": {"message": "worker crashed"},
        "links": {
            "development_ticket_id": "dticket.crashed",
            "builder_repair_id": "repair.crashed",
        },
    }

    class CrashingWorker:
        node_id = "devnode.crashed"

        def run_once(self, *, task_id=None):  # noqa: ARG002
            raise ValueError("invalid task MCP profile")

    class FakeWorkflow:
        def transition(self, *args, **kwargs):  # noqa: ARG002
            return {"ok": True}

    service.worker_factory = CrashingWorker
    monkeypatch.setattr(
        type(service.factory),
        "fail_task",
        lambda self, report: failed_reports.append(report),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_find_session_by_id",
        lambda self, session_id: dict(session),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(session),
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_save_session", lambda self, value: None
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_sync_linked_development_ticket_tasks",
        lambda self, value: synced.append(dict(value)) or dict(value),
    )

    service._run_worker(session["session_id"])

    assert failed_reports == [
        {
            "task_id": "task.crashed",
            "node_id": "devnode.crashed",
            "message": "ValueError: invalid task MCP profile",
            "retryable": True,
        }
    ]
    assert [item["status"] for item in synced] == ["failed"]


def test_finalize_reconciles_exact_canonical_checkpoint_without_replay(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service.materialize_on_completion = True
    saved: list[dict] = []
    notified: list[dict] = []

    class FakeWorkflow:
        def describe(self, object_type, object_id):  # noqa: ARG002
            return {
                "generation": 4,
                "automation": {
                    "status": "completed",
                    "head_task_id": "task.1",
                    "completed_at": "2026-08-18T02:40:45+00:00",
                },
                "delivery": {
                    "status": "checkpoint",
                    "checkpoint_change_id": "change-1",
                    "package_digest": "sha256:" + "1" * 64,
                    "source_revision": "forge-1",
                    "version": "0.1.1",
                },
            }

    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda *args, **kwargs: pytest.fail("Forge checkpoint must not be replayed"),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda *args, **kwargs: pytest.fail("DEV activation must not be replayed"),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)) or dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: notified.append(dict(value)) or dict(value),
    )

    service._finalize_completed_session(
        {
            "schema": "adaos.builder.automation_session.v1",
            "session_id": "automation.skill.research_skill",
            "object_type": "skill",
            "object_id": "research_skill",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "commit_ready",
            "finalizing_task_id": "task.1",
        }
    )

    assert saved[-1]["status"] == "completed"
    assert saved[-1]["completion_readiness"]["ok"] is True
    checkpoint = saved[-1]["completion_readiness"]["vcs_checkpoints"][0]
    assert checkpoint["reconciled_from"] == "canonical_builder_workflow"
    assert checkpoint["package_digest"] == "sha256:" + "1" * 64
    assert notified[-1]["status"] == "completed"


def test_finalize_reenters_failed_workflow_for_checkpoint_reconciliation(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []
    transitions: list[tuple[str, dict]] = []

    class FakeWorkflow:
        def snapshot_current_automation(self, *args, **kwargs):  # noqa: ARG002
            return {"path": "automation/task.1"}

        def describe(self, *args, **kwargs):  # noqa: ARG002
            return {"active_phase": "automation", "automation": {"status": "failed"}}

        def transition(self, object_type, object_id, event, **kwargs):  # noqa: ARG002
            transitions.append((event, dict(kwargs.get("metadata") or {})))
            return {"workflow": {"delivery": {"status": "checkpoint"}}}

    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: [
            {
                "ok": True,
                "kind": "skill",
                "name": "research_skill",
                "version": "0.1.1",
                "commit": "forge-1",
                "package_digest": "sha256:" + "1" * 64,
                "source_revision": "forge-1",
            }
        ],
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda self, skill_id, **kwargs: {"ok": True, "id": skill_id},
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_project_version", lambda *args: "0.1.1"
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.skill.research_skill",
            "object_type": "skill",
            "object_id": "research_skill",
            "companion_skill_ids": ["research_skill"],
            "webspace_id": "desktop-dev",
            "current_task_id": "task.1",
            "change_id": "change-reconciled",
            "status": "commit_ready",
        }
    )

    assert [event for event, _metadata in transitions] == [
        "automation_iteration_started",
        "automation_completed",
        "checkpoint_recorded",
    ]
    assert transitions[0][1]["reconciliation"] is True
    assert saved[-1]["status"] == "completed"


@pytest.mark.parametrize(
    ("binding_updated_at", "expected_preview_calls", "expected_transition"),
    [
        ("2026-07-29T03:45:00+00:00", 1, "followed_completed_work"),
        ("2026-07-29T03:50:00+00:00", 0, "preserved_user_selection"),
    ],
)
def test_finalize_follows_completed_automation_only_when_preview_choice_is_unchanged(
    tmp_path: Path,
    monkeypatch,
    binding_updated_at: str,
    expected_preview_calls: int,
    expected_transition: str,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    saved: list[dict] = []
    preview_calls: list[dict] = []
    public_target = {
        "schema": "adaos.builder.preview_target.v1",
        "object_type": "scenario",
        "object_id": "recipes",
        "stage": "publication",
        "revision": "0.1.0",
        "follow_active": False,
    }

    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: [
            {
                "ok": True,
                "kind": "scenario",
                "name": "recipes",
                "commit": "forge-1",
                "package_digest": "sha256:" + "1" * 64,
                "source_revision": "forge-1",
            }
        ],
    )

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        def get_workspace_binding(self, source_webspace_id):  # noqa: ARG002
            return {
                "preview_webspace_id": "desktop-dev",
                "updated_at": binding_updated_at,
                "preview_target": public_target,
            }

    class FakeWorkflow:
        def snapshot_current_automation(self, *args, **kwargs):  # noqa: ARG002
            return {"path": "automation/0.1.1"}

        def describe(self, *args, **kwargs):  # noqa: ARG002
            return {"active_phase": "automation"}

        def transition(self, *args, **kwargs):  # noqa: ARG002
            return {"delivery": {"status": "checkpoint"}}

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.select_target",
        lambda *args, **kwargs: preview_calls.append(dict(kwargs))
        or {"ok": True, "preview_webspace_id": "desktop-dev"},
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "preview_binding_at_submit": {
                "captured": True,
                "updated_at": "2026-07-29T03:45:00+00:00",
                "target": public_target,
            },
        }
    )

    assert len(preview_calls) == expected_preview_calls
    if preview_calls:
        assert preview_calls[0]["stage"] == "automation"
        assert preview_calls[0]["follow_active"] is True
    assert (
        saved[-1]["completion_readiness"]["preview_transition"]["status"]
        == expected_transition
    )
    assert saved[-1]["status"] == "completed"


def test_finalize_records_reconciliation_failure_as_durable_gate_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []
    transitions: list[str] = []

    monkeypatch.setattr(
        BuilderAutomationService,
        "_reconcile_completed_workflow",
        lambda self, session: (_ for _ in ()).throw(
            ValueError("Application Final Verification evidence is unavailable")
        ),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_report_publication_gate_failure",
        lambda self, *args, **kwargs: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_sync_linked_development_ticket_tasks",
        lambda self, value: dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            transition=lambda _kind, _name, action, **_kwargs: transitions.append(
                action
            )
        ),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "commit_ready",
            "completion_readiness": {"task_id": "task.1", "vcs_checkpoints": [
                {"ok": True, "source_revision": "confirmed-source"}]},
        }
    )

    assert saved[-1]["status"] == "failed"
    assert saved[-1]["last_failure"]["stage"] == "live_readiness"
    assert saved[-1]["completion_readiness"]["vcs_checkpoints"] == [
        {"ok": True, "source_revision": "confirmed-source"}]
    assert "Final Verification evidence" in saved[-1]["last_failure"]["message"]
    assert transitions == ["automation_failed"]


@pytest.mark.parametrize("error_number,reason,wrapped", [(28, "storage_capacity", False), (30, "storage_read_only", False), (111, "runtime_unavailable", False), (111, "runtime_unavailable", True)])
def test_environment_interruption_preserves_result_and_disables_paid_source_repair(tmp_path, monkeypatch, error_number, reason, wrapped):
    import errno
    from adaos.services.development_tickets import DevelopmentTicketService
    error_number = {28: errno.ENOSPC, 30: errno.EROFS, 111: errno.ECONNREFUSED}[error_number]
    environment_error = OSError(error_number, "injected environment fault")
    if wrapped:
        import requests
        environment_error = requests.ConnectionError(environment_error)
    service = _service(tmp_path)
    events = []
    monkeypatch.setattr(BuilderAutomationService, "_publish_lifecycle_notification",
        lambda self, session, **kwargs: events.append(kwargs))
    monkeypatch.setattr(BuilderAutomationService, "_reconcile_completed_workflow",
        lambda *args: (_ for _ in ()).throw(environment_error))
    monkeypatch.setattr(BuilderAutomationService, "_sync_linked_development_ticket_tasks", lambda self, value: dict(value))
    session = {"session_id": "automation.scenario.recipes", "object_type": "scenario", "object_id": "recipes",
        "webspace_id": "owned-test", "current_task_id": "task.retained", "change_id": "change-retained",
        "status": "commit_ready", "last_result": {"summary": "validated paid result"},
        "task": {"task_id": "task.retained", "status": "completed", "result": {"summary": "validated paid result"}}}
    service._save_session(session)
    service._finalize_completed_session(session)
    from dataclasses import replace
    # A fresh service reads the durable interruption, without in-memory state.
    retained = replace(service).get_session("scenario", "recipes")
    assert retained["last_result"] == session["last_result"]
    assert retained["last_failure"]["failure_class"] == "environment_interruption"
    assert retained["last_failure"]["details"]["reason"] == reason
    assert retained["last_failure"]["details"]["model_rerun_required"] is False
    ticket_id = retained["completion_readiness"]["publication_gate_failure"]["ticket_id"]
    ticket = DevelopmentTicketService(state_dir=service.state_dir).get_ticket(ticket_id)
    assert ticket["policy"]["run_policy"] == "await_environment_recovery"
    assert ticket["policy"]["autonomous_repair_eligible"] is False
    assert any("Проверенный результат сохранён" in event["message"] for event in events)
    before = len(events)
    service._save_session(retained)
    assert len(events) == before  # Reopen does not repeat the interruption.


def test_finalize_preserves_checkpoint_when_builder_host_becomes_inactive(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    saved: list[dict] = []
    preview_calls: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: [
            {
                "ok": True,
                "kind": "scenario",
                "name": "recipes",
                "version": "0.1.1",
                "commit": "forge-1",
                "package_digest": "sha256:" + "1" * 64,
                "source_revision": "forge-1",
            }
        ],
    )

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        def get_workspace_binding(self, source_webspace_id):  # noqa: ARG002
            return {
                "preview_webspace_id": "desktop-dev-dev",
                "preview_target": {
                    "object_type": "scenario",
                    "object_id": "recipes",
                    "stage": "prototype",
                    "follow_active": True,
                },
            }

        def resolve_builder_context(self, source_webspace_id):  # noqa: ARG002
            raise ValueError("Builder is not active in Webspace 'desktop-dev'")

        async def ensure_dev_webspace(self, *args, **kwargs):  # noqa: ARG002
            raise AssertionError("Inactive Builder must not reclaim Preview")

    class FakeWorkflow:
        def snapshot_current_automation(self, *args, **kwargs):  # noqa: ARG002
            return {"path": "automation/0.1.1"}

        def describe(self, *args, **kwargs):  # noqa: ARG002
            return {"active_phase": "automation"}

        def transition(self, *args, **kwargs):  # noqa: ARG002
            return {"workflow": {"delivery": {"status": "checkpoint"}}}

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.select_target",
        lambda *args, **kwargs: preview_calls.append(dict(kwargs)) or {"ok": True},
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop-dev",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "commit_ready",
        }
    )

    readiness = saved[-1]["completion_readiness"]
    assert saved[-1]["status"] == "completed"
    assert readiness["ok"] is True
    assert readiness["materialization"]["skipped"] == "builder_host_inactive"
    assert readiness["preview_transition"]["reason"] == "builder_host_inactive"
    assert preview_calls == []


def test_finalize_runs_browser_feedback_after_builder_host_becomes_inactive(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []
    calls: list[str] = []
    candidate_application = {"id": "recipes", "version": "0.1.1", "stage": "alpha"}

    monkeypatch.setattr(
        "adaos.services.core_update_policy.current_env_type", lambda: "dev"
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_reconcile_completed_workflow",
        lambda self, session: None,
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: [
            {
                "ok": True,
                "kind": "scenario",
                "name": "recipes",
                "version": "0.1.1",
                "commit": "forge-1",
                "package_digest": "sha256:" + "1" * 64,
                "source_revision": "forge-1",
            }
        ],
    )

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        def get_workspace_binding(self, source_webspace_id):  # noqa: ARG002
            return {
                "preview_webspace_id": "desktop-dev",
                "preview_target": {
                    "object_type": "scenario",
                    "object_id": "recipes",
                    "stage": "automation",
                    "revision": "task.previous",
                    "application": {"id": "recipes", "version": "0.1.0", "stage": "alpha"},
                    "follow_active": True,
                },
            }

        def set_preview_target(self, **kwargs):  # noqa: ANN003
            calls.append(f"pin:{kwargs['target']['revision']}")
            assert kwargs["target"]["application"] == candidate_application
            assert kwargs["target"]["label"] == "active: recipes · 0.1.1"
            return {"preview_target": kwargs["target"]}

        def set_active_draft(self, **kwargs):  # noqa: ANN003
            calls.append(f"select:{kwargs['runtime_scenario_id']}")
            return {}

        def resolve_builder_context(self, source_webspace_id):  # noqa: ARG002
            raise ValueError("Builder is not active in Webspace 'desktop'")

        async def ensure_dev_webspace(self, source_webspace_id, **kwargs):  # noqa: ARG002
            assert kwargs.get("prepare_runtime") is False
            calls.append("materialize")
            return {
                "preview_webspace_id": "desktop-dev",
                "runtime": {},
                "dev_webspace": {"id": "desktop-dev", "kind": "dev"},
            }

    class FakeBrowserFeedback:
        def evaluate(self, **kwargs):  # noqa: ANN003
            calls.append("browser_feedback")
            return {"ok": True, "status": "passed", "task_id": kwargs["task_id"]}

    class FakeWorkflow:
        def snapshot_current_automation(self, *args, **kwargs):  # noqa: ARG002
            return {"path": "automation/0.1.1", "application": candidate_application}

        def describe(self, *args, **kwargs):  # noqa: ARG002
            return {"active_phase": "automation", "automation": {}}

        def transition(self, *args, **kwargs):  # noqa: ARG002
            return {"workflow": {"delivery": {"status": "checkpoint"}}}

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.materialize_revision_via_owner",
        lambda webspace_id, **_kwargs: {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "room_prewarm": {
                "ok": True,
                "ready": True,
                "webspace_id": webspace_id,
                "owner_handoff_mode": "direct_owner_loop",
            },
        },
    )
    service.browser_feedback_service = FakeBrowserFeedback()
    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "commit_ready",
        }
    )

    readiness = saved[-1]["completion_readiness"]
    assert calls == [
        "select:recipes",
        "pin:task.1",
        "materialize",
        "browser_feedback",
    ]
    assert readiness["browser_feedback"]["status"] == "passed"
    assert readiness["materialization"]["source"] == "candidate_browser_feedback"
    assert readiness["materialization"]["room_prewarm"] == {
        "ok": True,
        "ready": True,
        "webspace_id": "desktop-dev",
        "owner_handoff_mode": "direct_owner_loop",
    }


def test_browser_feedback_temporarily_borrows_and_restores_unrelated_preview(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[tuple[str, str, str]] = []
    previous = {
        "schema": "adaos.builder.preview_target.v1",
        "object_type": "scenario",
        "object_id": "web_desktop",
        "scenario_id": "web_desktop",
        "stage": "prototype",
        "revision": "004",
        "follow_active": False,
    }

    class FakeWorkbench:
        def __init__(self, **_kwargs):
            pass

        def get_workspace_binding(self, _source_webspace_id):
            return {
                "preview_webspace_id": "desktop-dev",
                "preview_target": previous,
            }

        def set_preview_target(self, *, source_webspace_id, target):
            calls.append(
                (
                    "select",
                    source_webspace_id,
                    str(target.get("object_id") or ""),
                )
            )
            return {"preview_target": dict(target)}

        def set_active_draft(
            self,
            *,
            source_webspace_id,
            runtime_scenario_id,
            **_kwargs,
        ):
            calls.append(("prepare", source_webspace_id, runtime_scenario_id))
            return {}

        async def ensure_dev_webspace(
            self, source_webspace_id, *, runtime_scenario_id, **_kwargs
        ):
            assert _kwargs.get("prepare_runtime") is False
            calls.append(
                (
                    "topology",
                    source_webspace_id,
                    f"{runtime_scenario_id}:force={_kwargs.get('force_runtime_reload')}",
                )
            )
            return {
                "preview_webspace_id": "desktop-dev",
                "runtime": {},
                "dev_webspace": {"id": "desktop-dev", "kind": "dev"},
            }

    def fake_owner_materialize(
        webspace_id,
        *,
        scenario_id,
        revision,
        preview_stage,
        **_kwargs,
    ):
        calls.append(("owner", scenario_id, f"{preview_stage}:{revision}"))
        return {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
            "room_prewarm": {
                "ok": True,
                "ready": True,
                "webspace_id": webspace_id,
                "owner_handoff_mode": "direct_owner_loop",
            },
        }

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.materialize_revision_via_owner",
        fake_owner_materialize,
    )

    materialized = service._materialize_candidate_for_browser_feedback(
        {
            "object_type": "scenario",
            "object_id": "applications",
            "current_task_id": "task.applications",
        },
        webspace_id="desktop",
    )
    restored = service._restore_preview_after_browser_feedback(materialized)

    assert materialized["temporary_preview_override"] is True
    assert materialized["previous_preview_target"] == previous
    assert restored["ok"] is True
    assert calls == [
        ("prepare", "desktop", "applications"),
        ("select", "desktop", "applications"),
        ("topology", "desktop", "applications:force=None"),
        ("owner", "applications", "automation:task.applications"),
        ("prepare", "desktop", "web_desktop"),
        ("select", "desktop", "web_desktop"),
        ("topology", "desktop", "web_desktop:force=None"),
        ("owner", "web_desktop", "prototype:004"),
    ]


@pytest.mark.parametrize("preview_available", [True, False])
def test_browser_feedback_resolves_preview_to_its_builder_owner(
    tmp_path: Path,
    monkeypatch,
    preview_available: bool,
) -> None:
    service = _service(tmp_path)
    calls: list[tuple[str, str]] = []

    class FakeWorkbench:
        def __init__(self, **_kwargs):
            pass

        def resolve_source_webspace_id(self, webspace_id):
            calls.append(("resolve", webspace_id))
            return "desktop"

        def get_workspace_binding(self, source_webspace_id):
            calls.append(("binding", source_webspace_id))
            return {"preview_webspace_id": "desktop-dev", "preview_target": {}}

        def set_active_draft(self, *, source_webspace_id, **_kwargs):
            calls.append(("prepare", source_webspace_id))
            return {}

        def set_preview_target(self, *, source_webspace_id, **_kwargs):
            calls.append(("select", source_webspace_id))
            return {}

        async def ensure_dev_webspace(self, source_webspace_id, **_kwargs):
            assert _kwargs.get("prepare_runtime") is False
            calls.append(("topology", source_webspace_id))
            if not preview_available:
                return {"preview_webspace_id": "desktop-dev", "runtime": {}, "dev_webspace": {
                    "ok": False, "error": "dev_webspace_unavailable",
                    "detail": "WorkspaceDeletedError: workspace_deleted:desktop-dev"}}
            return {
                "preview_webspace_id": "desktop-dev",
                "runtime": {},
                "dev_webspace": {"id": "desktop-dev", "kind": "dev"},
            }

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.materialize_revision_via_owner",
        lambda webspace_id, **_kwargs: {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "room_prewarm": {
                "ok": True,
                "ready": True,
                "webspace_id": webspace_id,
                "owner_handoff_mode": "direct_owner_loop",
            },
        },
    )

    current = {"object_type": "scenario", "object_id": "web_desktop", "current_task_id": "task.management"}
    if preview_available:
        materialized = service._materialize_candidate_for_browser_feedback(current, webspace_id="desktop-dev")
        assert materialized["requested_webspace_id"] == "desktop-dev"
        assert materialized["webspace_id"] == "desktop"
        assert materialized["preview_webspace_id"] == "desktop-dev"
    else:
        with pytest.raises(RuntimeError, match="workspace_deleted:desktop-dev"):
            service._materialize_candidate_for_browser_feedback(current, webspace_id="desktop-dev")
    assert calls == [
        ("resolve", "desktop-dev"),
        ("binding", "desktop"),
        ("prepare", "desktop"),
        ("select", "desktop"),
        ("topology", "desktop"),
    ]


def test_authorized_skill_ui_change_reloads_paired_dev_webspace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    source = service.dev_scenarios_root / "recipes" / "webui.json"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        '{"schema":"adaos.webui.v1","ui":{"application":{}}}\n',
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    class FakeWorkbench:
        def __init__(self, **_kwargs):
            pass

        def resolve_source_webspace_id(self, webspace_id):
            assert webspace_id == "desktop-dev"
            return "desktop"

        def get_workspace_binding(self, source_webspace_id):
            assert source_webspace_id == "desktop"
            return {"preview_webspace_id": "desktop-dev"}

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.ensure_dev_webspace_via_owner",
        lambda scenario_id, **kwargs: {
            "ok": True,
            "accepted": True,
            "webspace_id": kwargs["requested_id"],
        },
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.reload_via_owner",
        lambda webspace_id, **kwargs: calls.append(
            (webspace_id, kwargs["scenario_id"])
        )
        or {"ok": True, "accepted": True, "webspace_id": webspace_id},
    )

    receipt = service._materialize_authorized_ui_change(
        {
            "object_type": "skill",
            "object_id": "recipes_control_skill",
            "current_task_id": "task.ui-fix",
            "ui_change_authorization": {
                "project_id": "recipes",
                "digest": "sha256:authorization",
            },
        },
        webspace_id="desktop-dev",
    )

    assert calls == [("desktop-dev", "recipes")]
    assert receipt["ok"] is True
    assert receipt["source"] == "authorized_ui_change"
    assert receipt["scenario_id"] == "recipes"
    assert receipt["source_webspace_id"] == "desktop"
    assert receipt["preview_webspace_id"] == "desktop-dev"
    assert receipt["task_id"] == "task.ui-fix"
    assert receipt["source_digest"] == "sha256:" + hashlib.sha256(
        source.read_bytes()
    ).hexdigest()
    assert receipt["authorization_digest"] == "sha256:authorization"


def test_authorized_builder_ui_change_reloads_self_host_without_nested_dev(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    source = service.dev_scenarios_root / "builder" / "webui.json"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(
        '{"schema":"adaos.webui.v1","ui":{"application":{}}}\n',
        encoding="utf-8",
    )
    calls: list[tuple[str, str, str]] = []

    class FakeWorkbench:
        def __init__(self, **_kwargs):
            pass

        def resolve_source_webspace_id(self, webspace_id):
            assert webspace_id == "desktop-dev"
            return "desktop-dev"

        async def ensure_dev_webspace(self, *_args, **_kwargs):
            raise AssertionError("self-hosted Builder must not allocate nested DEV")

    def fake_reload(webspace_id, *, scenario_id, request_source, **_kwargs):
        calls.append((webspace_id, scenario_id, request_source))
        return {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
            "source_mode": "dev",
        }

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.reload_via_owner",
        fake_reload,
    )

    receipt = service._materialize_authorized_ui_change(
        {
            "object_type": "skill",
            "object_id": "builder_sdk_control_skill",
            "current_task_id": "task.builder-ui",
            "ui_change_authorization": {
                "project_id": "builder",
                "digest": "sha256:builder-authorization",
            },
        },
        webspace_id="desktop-dev",
    )

    assert calls == [
        (
            "desktop-dev",
            "builder",
            "builder.automation.authorized_ui_change",
        )
    ]
    assert receipt["preview_webspace_id"] == "desktop-dev"
    assert receipt["source_webspace_id"] == "desktop-dev"
    assert receipt["webspace_id"] == "desktop-dev"


def test_browser_feedback_restore_advances_follow_active_automation_revision(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[tuple[str, str, str]] = []
    snapshot_root = (
        tmp_path
        / "state"
        / "builder"
        / "workflow_snapshots"
        / "scenario"
        / "web_desktop"
        / "automation"
    )
    snapshot_root.mkdir(parents=True)
    (snapshot_root / "snapshot.json").write_text(
        json.dumps(
            {
                "object_type": "scenario",
                "object_id": "web_desktop",
                "task_id": "task.current",
            }
        ),
        encoding="utf-8",
    )

    class FakeWorkbench:
        def __init__(self, **_kwargs):
            pass

        def set_active_draft(
            self, *, source_webspace_id, runtime_scenario_id, **_kwargs
        ):
            calls.append(("prepare", source_webspace_id, runtime_scenario_id))
            return {}

        def set_preview_target(self, *, source_webspace_id, target):
            calls.append(
                (
                    "select",
                    source_webspace_id,
                    str(target.get("revision") or ""),
                )
            )
            return {"preview_target": dict(target)}

        async def ensure_dev_webspace(
            self, source_webspace_id, *, runtime_scenario_id, **_kwargs
        ):
            assert _kwargs.get("prepare_runtime") is False
            calls.append(("topology", source_webspace_id, runtime_scenario_id))
            return {
                "preview_webspace_id": "desktop-dev",
                "runtime": {},
                "dev_webspace": {"id": "desktop-dev", "kind": "dev"},
            }

    def fake_owner_materialize(
        webspace_id,
        *,
        scenario_id,
        revision,
        preview_stage,
        **_kwargs,
    ):
        calls.append(("owner", scenario_id, f"{preview_stage}:{revision}"))
        return {"ok": True, "accepted": True, "webspace_id": webspace_id}

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.materialize_revision_via_owner",
        fake_owner_materialize,
    )

    restored = service._restore_preview_after_browser_feedback(
        {
            "temporary_preview_override": True,
            "webspace_id": "desktop",
            "previous_preview_target": {
                "object_type": "project",
                "object_id": "web_desktop",
                "scenario_id": "web_desktop",
                "stage": "automation",
                "revision": "task.stale",
                "follow_active": True,
            },
        }
    )

    assert restored["ok"] is True
    assert restored["restored"] is True
    assert restored["adjustment"] == {
        "reason": "follow_active_revision_advanced",
        "requested_revision": "task.stale",
        "retained_revision": "task.current",
    }
    assert calls == [
        ("prepare", "desktop", "web_desktop"),
        ("select", "desktop", "task.current"),
        ("topology", "desktop", "web_desktop"),
        ("owner", "web_desktop", "automation:task.current"),
    ]


def test_browser_feedback_restore_preserves_candidate_when_exact_revision_expired(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("an unavailable target must not replace the candidate")
        ),
    )

    restored = service._restore_preview_after_browser_feedback(
        {
            "temporary_preview_override": True,
            "webspace_id": "desktop",
            "previous_preview_target": {
                "object_type": "scenario",
                "object_id": "web_desktop",
                "scenario_id": "web_desktop",
                "stage": "automation",
                "revision": "task.expired",
                "follow_active": False,
            },
        }
    )

    assert restored == {
        "ok": False,
        "restored": False,
        "status": "unavailable",
        "reason": "previous_preview_revision_not_retained",
        "webspace_id": "desktop",
        "scenario_id": "web_desktop",
        "requested_revision": "task.expired",
        "retained_revision": None,
        "candidate_preview_retained": True,
    }


def test_browser_feedback_timeout_is_not_sent_to_codex_repair() -> None:
    assert (
        BuilderAutomationService._browser_feedback_is_repairable(
            {
                "ok": False,
                "timed_out": True,
                "exit_code": 124,
                "report": {
                    "passed": False,
                    "samples": [],
                    "failure": "browser_feedback_timeout",
                },
            }
        )
        is False
    )
    assert (
        BuilderAutomationService._browser_feedback_is_repairable(
            {
                "ok": False,
                "timed_out": False,
                "exit_code": 1,
                "report": {
                    "passed": False,
                    "samples": [
                        {"layout": "compact", "hard_failures": ["horizontal overflow"]}
                    ],
                },
            }
        )
        is True
    )


def test_browser_feedback_inner_wait_timeout_is_not_an_application_repair():
    sample = {"checks": [], "hard_failures": ["page.waitForFunction: Timeout 90000ms exceeded."]}
    receipt = {"timed_out": False, "exit_code": 1, "report": {"samples": [sample]}}
    assert BuilderAutomationService._browser_feedback_is_repairable(receipt) is False
    sample["hard_failures"].append("horizontal overflow")
    assert BuilderAutomationService._browser_feedback_is_repairable(receipt) is True


def test_browser_feedback_client_connection_refused_is_not_an_application_repair():
    client_url = "http://127.0.0.1:8100/"
    receipt = {
        "runtime_url": "http://127.0.0.1:8777",
        "report": {
            "client_url": client_url,
            "samples": [
                {
                    "layout": "wide",
                    "request_failures": [
                        {
                            "status": 0,
                            "url": client_url + "?scenario_id=media_center",
                            "error": "net::ERR_CONNECTION_REFUSED",
                        }
                    ],
                    "hard_failures": [
                        "page.goto: net::ERR_CONNECTION_REFUSED",
                        "performance.initial_data_observation_missing",
                    ],
                }
            ],
        },
    }

    assert BuilderAutomationService._browser_feedback_is_repairable(receipt) is False


def test_browser_feedback_respects_fault_owner_source_rewrite_denial():
    receipt = {
        "fault_attribution": {
            "classification": "insufficient_evidence",
            "source_rewrite_authorized": False,
        },
        "report": {
            "samples": [
                {"layout": "wide", "hard_failures": ["horizontal overflow"]}
            ]
        },
    }

    assert BuilderAutomationService._browser_feedback_is_repairable(receipt) is False


def test_platform_cold_start_budget_does_not_trigger_application_repair():
    receipt = {
        "report": {
            "samples": [
                {
                    "layout": "wide",
                    "authoritative_data_settled": True,
                    "request_failures": [],
                    "hard_failures": ["performance.initial_data_budget_exceeded"],
                    "performance": {
                        "violations": ["initial_data_budget_exceeded"],
                        "slowest_reads": [
                            {
                                "path": "/api/component-updates",
                                "tool": None,
                                "duration_ms": 1594,
                            },
                            {
                                "path": "/api/development-tickets",
                                "tool": None,
                                "duration_ms": 1520,
                            },
                        ],
                    },
                },
                {
                    "layout": "compact",
                    "authoritative_data_settled": True,
                    "request_failures": [],
                    "hard_failures": [],
                    "performance": {"violations": [], "slowest_reads": []},
                },
            ]
        }
    }

    assert BuilderAutomationService._browser_feedback_is_repairable(receipt) is False

    receipt["report"]["samples"][0]["performance"]["slowest_reads"].append(
        {
            "path": "/api/tools/call",
            "tool": "media_center_skill:home",
            "duration_ms": 1800,
        }
    )
    assert BuilderAutomationService._browser_feedback_is_repairable(receipt) is True


def test_publication_browser_gate_is_deferred_only_for_selected_trial_prerequisite():
    session = {
        "current_task_id": "task.publication",
        "links": {"development_ticket_id": "dticket.publication"},
        "implementation_brief": {"policy": {"publication_required": True}},
    }

    def sample(layout: str) -> dict:
        detail = (
            "local skill 'site_studio_skill', tool 'query_publication' is unavailable: "
            "selected Site Studio Trial is unavailable"
        )
        return {
            "layout": layout,
            "checks": [
                {
                    "kind": "authoritative-data-settlement",
                    "states": [
                        {"id": "sections", "state": "ready"},
                        {"id": "publication_plan", "state": "error"},
                    ],
                }
            ],
            "page_errors": [],
            "foreign_api_origins": [],
            "request_failures": [
                {
                    "status": 404,
                    "diagnostic": {
                        "tool": "site_studio_skill:query_publication",
                        "detail": detail,
                    },
                }
            ],
            "hard_failures": [
                "Data is not authoritative at initial: publication_plan=error",
                "HTTP 404 POST /api/tools/call "
                "[tool=site_studio_skill:query_publication detail=" + detail + "]",
            ],
            "authoritative_data_settled": False,
            "performance": {"violations": []},
        }

    receipt = {
        "ok": False,
        "exit_code": 1,
        "receipt_path": "browser/receipt.json",
        "receipt_digest": "sha256:" + "1" * 64,
        "report": {"samples": [sample("wide"), sample("compact")]},
    }

    deferred = BuilderAutomationService._defer_browser_feedback_until_trial(
        session, receipt
    )
    assert deferred == {
        "schema": "adaos.builder.deferred_browser_gate.v1",
        "status": "deferred",
        "gate": "post_trial_browser_qualification",
        "reason": "selected_immutable_trial_required",
        "prerequisite": "immutable_project_trial_selected_in_addressed_webspace",
        "task_id": "task.publication",
        "receipt_path": "browser/receipt.json",
        "receipt_digest": "sha256:" + "1" * 64,
        "layouts": ["wide", "compact"],
        "failed_tool": "query_publication",
        "failed_tools": ["query_publication"],
        "failed_request_count": 2,
        "deferred_observations": [],
    }

    receipt["report"]["samples"][0]["hard_failures"].append(
        "performance.first_useful_data_budget_exceeded"
    )
    receipt["report"]["samples"][0]["performance"]["violations"] = [
        "first_useful_data_budget_exceeded"
    ]
    deferred = BuilderAutomationService._defer_browser_feedback_until_trial(
        session, receipt
    )
    assert deferred is not None
    assert deferred["deferred_observations"] == [
        "performance.first_useful_data_budget_exceeded"
    ]

    receipt["report"]["samples"][0]["performance"]["violations"].append(
        "initial_data_wait_budget_exceeded"
    )
    assert (
        BuilderAutomationService._defer_browser_feedback_until_trial(session, receipt)
        is None
    )
    receipt["report"]["samples"][0]["performance"]["violations"] = []
    receipt["report"]["samples"][0]["hard_failures"].pop()
    receipt["report"]["samples"][0]["hard_failures"].append("horizontal overflow")
    assert (
        BuilderAutomationService._defer_browser_feedback_until_trial(session, receipt)
        is None
    )


def test_publication_browser_gate_defers_domain_and_publication_trial_sources():
    session = {
        "current_task_id": "task.publication-domains",
        "links": {"development_ticket_id": "dticket.publication"},
        "implementation_brief": {"policy": {"publication_required": True}},
    }

    def sample(layout: str) -> dict:
        request_failures = []
        hard_failures = [
            "Data is not authoritative at initial: "
            "publication_plan=error, publication_domains=error"
        ]
        for tool in ("query_publication", "query_domains"):
            detail = (
                f"local skill 'site_studio_skill', tool '{tool}' is unavailable: "
                "selected Site Studio Trial is unavailable"
            )
            request_failures.append(
                {
                    "status": 404,
                    "diagnostic": {
                        "tool": f"site_studio_skill:{tool}",
                        "detail": detail,
                    },
                }
            )
            hard_failures.append(
                "HTTP 404 POST /api/tools/call "
                f"[tool=site_studio_skill:{tool} detail={detail}]"
            )
        return {
            "layout": layout,
            "checks": [
                {
                    "kind": "authoritative-data-settlement",
                    "states": [
                        {"id": "sections", "state": "ready"},
                        {"id": "publication_plan", "state": "error"},
                        {"id": "publication_domains", "state": "error"},
                    ],
                }
            ],
            "page_errors": [],
            "foreign_api_origins": [],
            "request_failures": request_failures,
            "hard_failures": hard_failures,
            "authoritative_data_settled": False,
            "performance": {"violations": []},
        }

    deferred = BuilderAutomationService._defer_browser_feedback_until_trial(
        session,
        {
            "exit_code": 1,
            "report": {"samples": [sample("wide"), sample("compact")]},
        },
    )
    assert deferred is not None
    assert deferred["failed_tools"] == ["query_domains", "query_publication"]
    assert deferred["failed_request_count"] == 4


def test_publication_browser_gate_without_trial_delivery_stays_blocking():
    receipt = {
        "exit_code": 1,
        "report": {
            "samples": [
                {
                    "layout": layout,
                    "checks": [
                        {
                            "kind": "authoritative-data-settlement",
                            "states": [{"id": "publication_plan", "state": "error"}],
                        }
                    ],
                    "request_failures": [
                        {
                            "status": 404,
                            "diagnostic": {
                                "tool": "site_studio_skill:query_publication",
                                "detail": "selected Site Studio Trial is unavailable",
                            },
                        }
                    ],
                    "hard_failures": [
                        "Data is not authoritative: publication_plan=error"
                    ],
                }
                for layout in ("wide", "compact")
            ]
        },
    }
    assert (
        BuilderAutomationService._defer_browser_feedback_until_trial({}, receipt)
        is None
    )


@pytest.mark.parametrize('settled', [True, False])
@pytest.mark.parametrize('journey', [None, {'ok':False,'repairable':True}])
def test_browser_feedback_reliability_probe_failure_is_not_sent_to_codex_repair(settled, journey) -> None:
    receipt = {
        "ok": False,
        "timed_out": False,
        "exit_code": 1,
        "report": {
            "passed": False,
            "samples": [
                {
                    "layout": "wide",
                    "authoritative_data_settled": True,
                    "hard_failures": [],
                    "request_failures": [],
                },
                {
                    "layout": "compact",
                    "authoritative_data_settled": True,
                    "hard_failures": [
                        "Console error: Failed to load resource: the server responded with a status of 503 (Service Unavailable)",
                        "HTTP 503 GET http://127.0.0.1:8777/api/node/reliability/runtime?webspace_id=desktop-dev",
                    ],
                    "request_failures": [
                        {
                            "method": "GET",
                            "status": 503,
                            "url": "http://127.0.0.1:8777/api/node/reliability/runtime?webspace_id=desktop-dev",
                        }
                    ],
                },
            ],
        },
    }
    for sample in receipt['report']['samples']:
        sample['authoritative_data_settled'] = settled
    if journey is not None:
        receipt['application_journey'] = journey
    assert BuilderAutomationService._browser_feedback_is_repairable(receipt) is False


def test_transient_core_read_failure_blocks_speculative_ui_repair():
    receipt={'runtime_url':'http://127.0.0.1:8777','report':{'samples':[{
        'hard_failures':['No visible WebUI widgets','Data did not settle'],
        'request_failures':[{'status':503,'url':'http://127.0.0.1:8777/api/admin/root_mcp/call'}]}]}}
    assert not BuilderAutomationService._browser_feedback_is_repairable(receipt)


def test_browser_feedback_repair_requires_authority_diagnosis_and_portable_evidence() -> None:
    instruction = BuilderAutomationService._browser_feedback_repair_instruction(
        {
            "report": {
                "samples": [
                    {
                        "layout": "wide",
                        "hard_failures": [
                            "Data did not settle at primary-selection: details=loading"
                        ],
                    }
                ]
            },
            "evidence": [
                {
                    "path": "D:/git/inimatic/adaos/.adaos/state/builder/browser_feedback/task.1/report.json"
                }
            ],
        }
    )

    assert "inspect the admitted MCP contract and runtime diagnostics" in instruction
    assert "Never add or restore prototypeFixture/prototypeFixtures" in instruction
    assert ".adaos/state/builder/browser_feedback/task.1/report.json" in instruction
    assert "D:/git/inimatic" not in instruction


@pytest.mark.parametrize(
    ("failure_message", "expected_stage"),
    [
        ("activation failed", "activation"),
        ("skill tests failed: test_demo", "tests"),
    ],
)
def test_finalize_records_live_readiness_failure_without_success_chat(
    tmp_path: Path,
    monkeypatch,
    failure_message: str,
    expected_stage: str,
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []
    notified: list[dict] = []
    synchronized: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: [{"ok": True, "commit": "forge-1"}],
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda self, *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError(failure_message)
        ),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: notified.append(dict(value)) or dict(value),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_sync_linked_development_ticket_tasks",
        lambda self, value: synchronized.append(dict(value)) or dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "status": "completed",
        }
    )

    assert saved[-1]["status"] == "failed"
    assert saved[-1]["last_failure"]["stage"] == expected_stage
    assert saved[-1]["completion_readiness"]["publication_gate_failure"]["ticket_id"]
    assert saved[-1]["progress"]["status"] == "failed"
    assert notified == []
    assert synchronized[-1]["status"] == "failed"


def test_prepare_dev_runtime_runs_slot_shaped_tests_before_activation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[tuple] = []

    class FakeManager:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        def _load_manifest(self, _skill_dir):
            return {"name": "research_skill", "version": "0.1.0"}

        def prepare_dev_runtime(self, skill_id, *, version_override, run_tests):
            calls.append(("prepare", skill_id, version_override, run_tests))
            return SimpleNamespace(
                version="0.1.0",
                slot="B",
                resolved_manifest=tmp_path / "resolved.manifest.json",
            )

        def activate_for_space(self, skill_id, **kwargs):
            calls.append(("activate", skill_id, kwargs["slot"]))
            return kwargs["slot"]

        def dev_runtime_status(self, skill_id):
            calls.append(("status", skill_id))
            return {"ready": True, "active": True, "version": "0.1.0"}

    class FakeDataLifecycle:
        def __init__(self, **kwargs):
            calls.append(("data_init", kwargs["skill_id"], kwargs["target_version"]))

        def prepare(self, callback):
            calls.append(("data_prepare",))
            return callback(), SimpleNamespace(
                to_dict=lambda: {"mode": "same_bucket_or_manager_owned"}
            )

        def complete(self, *, prepared, active_slot, runtime_status):
            calls.append(
                (
                    "data_complete",
                    prepared.version,
                    active_slot,
                    runtime_status["version"],
                )
            )
            return {"ok": True}

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        def get_workspace_binding(self, webspace_id):  # noqa: ARG002
            return {"preview_webspace_id": "desktop-dev"}

    fake_ctx = SimpleNamespace(
        skills_repo=object(),
        sql=object(),
        git=object(),
        paths=SimpleNamespace(
            dev_skills_dir=lambda: tmp_path / "dev" / "skills",
            base_dir=lambda: tmp_path,
        ),
        bus=None,
        caps=object(),
        settings=object(),
    )
    monkeypatch.setattr("adaos.services.agent_context.get_ctx", lambda: fake_ctx)
    monkeypatch.setattr("adaos.adapters.db.SqliteSkillRegistry", lambda sql: object())
    monkeypatch.setattr("adaos.services.skill.manager.SkillManager", FakeManager)
    monkeypatch.setattr(
        "adaos.services.applications.dev_data_lifecycle.LocalDevSkillDataLifecycle",
        FakeDataLifecycle,
    )
    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )

    result = service._prepare_and_activate_dev_skill(
        "research_skill", webspace_id="builder"
    )

    assert result["ok"] is True
    assert calls == [
        ("data_init", "research_skill", "0.1.0"),
        ("data_prepare",),
        ("prepare", "research_skill", "0.1.0", True),
        ("activate", "research_skill", "B"),
        ("status", "research_skill"),
        ("data_complete", "0.1.0", "B", "0.1.0"),
    ]
    assert result["tests_rerun"] is True
    assert result["data_lifecycle"]["activation"]["ok"] is True


def test_finalize_stops_before_checkpoint_when_consumer_acceptance_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    saved: list[dict] = []
    checkpoints: list[str] = []

    class FakeWorkflow:
        def snapshot_current_automation(self, *args, **kwargs):  # noqa: ARG002
            return {"path": "automation/task.1"}

        def transition(self, *args, **kwargs):  # noqa: ARG002
            return {"ok": True}

    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda self, skill_id, **kwargs: {
            "ok": True,
            "id": skill_id,
            "version": "0.1.0",
        },
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_run_development_acceptance",
        lambda self, session, **kwargs: {
            "schema": "adaos.builder.acceptance_summary.v1",
            "ok": False,
            "errors": ["consumer.contracts: prepare_attempt is incompatible"],
            "receipts": [],
        },
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: checkpoints.append("checkpoint") or [],
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.skill.research_skill",
            "development_session_id": "dev_research_skill",
            "object_type": "skill",
            "object_id": "research_skill",
            "companion_skill_ids": ["research_skill"],
            "webspace_id": "research-dev",
            "current_task_id": "task.1",
            "change_id": "change-1",
            "status": "completed",
        }
    )

    assert checkpoints == []
    assert saved[-1]["status"] == "failed"
    assert saved[-1]["last_failure"]["stage"] == "consumer_acceptance", [
        item.get("last_failure") for item in saved
    ]
    assert saved[-1]["completion_readiness"]["acceptance"]["ok"] is False


def test_consumer_acceptance_passes_declared_parameters_without_overriding_envelope(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []
    policy = {
        "project_ref": "project:research",
        "acceptance_profiles": ["research.consumer-contracts"],
        "acceptance_requirements": [
            {
                "id": "research.consumer-contracts",
                "profile": "research.consumer-contracts",
                "provider_ref": "skill:research_manager_skill",
                "operation": "validate_development_candidate",
                "required": True,
                "parameters": {"execute_workflow_smoke": True},
            }
        ],
        "context_members": [
            {
                "ref": "skill:research_manager_skill",
                "relation": "contract-consumer",
            }
        ],
        "instruction_inputs": [],
        "subject_refs": [],
        "contract_inputs": [],
    }

    from adaos.sdk.builder import development_sessions

    monkeypatch.setattr(development_sessions, "get", lambda _session_id: policy)

    class FakeManager:
        def __init__(self, **_kwargs):
            pass

        def run_tool(self, _provider_id, _operation, payload, **_kwargs):
            calls.append(dict(payload["request"]))
            return {
                "schema": "adaos.builder.acceptance_receipt.v1",
                "profile": "research.consumer-contracts",
                "ok": True,
                "checks": [],
                "errors": [],
            }

    fake_ctx = SimpleNamespace(
        skills_repo=object(),
        sql=object(),
        git=object(),
        paths=object(),
        bus=None,
        caps=object(),
        settings=object(),
    )
    monkeypatch.setattr("adaos.services.agent_context.get_ctx", lambda: fake_ctx)
    monkeypatch.setattr("adaos.adapters.db.SqliteSkillRegistry", lambda _sql: object())
    monkeypatch.setattr("adaos.services.skill.manager.SkillManager", FakeManager)

    result = service._run_development_acceptance(
        {
            "development_session_id": "dev-research",
            "object_type": "skill",
            "object_id": "research_candidate",
        },
        activations=[{"id": "research_candidate", "version": "0.1.0"}],
    )

    assert result["ok"] is True
    assert calls[0]["candidate_ref"] == "skill:research_candidate"
    assert calls[0]["profile"] == "research.consumer-contracts"
    assert calls[0]["execute_workflow_smoke"] is True


def test_finalize_compensates_failed_follow_active_preview_after_workflow_completion(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    saved: list[dict] = []
    notified: list[dict] = []
    transitions: list[str] = []

    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: [{"ok": True, "kind": "scenario", "name": "recipes", "commit": "forge-1",
                                "source_revision": "forge-1", "package_digest": "sha256:" + "1" * 64}],
    )

    class FakeWorkbench:
        def __init__(self, **kwargs):  # noqa: ARG002
            pass

        def get_workspace_binding(self, source_webspace_id):  # noqa: ARG002
            return {
                "preview_target": {
                    "stage": "prototype",
                    "revision": "UI 005",
                    "follow_active": True,
                }
            }

    class FakeWorkflow:
        def snapshot_current_automation(self, *args, **kwargs):  # noqa: ARG002
            return {"path": "automation/0.2.11"}

        def describe(self, object_type, object_id):  # noqa: ARG002
            return {"active_phase": "automation"}

        def transition(self, object_type, object_id, event, **kwargs):  # noqa: ARG002
            transitions.append(event)
            return {"active_phase": "automation"}

    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService", FakeWorkbench
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.preview.select_target",
        lambda *args, **kwargs: {  # noqa: ARG005
            "ok": False,
            "error": "webspace_rebuild_failed",
            "error_detail": "ValueError: invalid runtime projection",
        },
    )
    monkeypatch.setattr(
        BuilderAutomationService, "_workflow", lambda self: FakeWorkflow()
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_notify_completed_session",
        lambda self, value: notified.append(dict(value)) or dict(value),
    )

    service._finalize_completed_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "webspace_id": "desktop",
            "current_task_id": "task.1",
            "status": "completed",
        }
    )

    assert saved[-1]["status"] == "failed"
    assert saved[-1]["completion_readiness"]["ok"] is False
    assert (
        saved[-1]["completion_readiness"]["materialization"]["error"]
        == "webspace_rebuild_failed"
    )
    assert "invalid runtime projection" in saved[-1]["last_failure"]["message"]
    assert transitions == ["automation_completed", "automation_failed"]
    assert notified == []


def test_finalize_fails_when_forge_checkpoint_is_not_confirmed(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    saved: list[dict] = []
    activations: list[str] = []
    monkeypatch.setattr(
        BuilderAutomationService,
        "_checkpoint_completed_artifacts",
        lambda self, session: [
            {"ok": False, "kind": "scenario", "name": "recipes", "error": "504"}
        ],
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_prepare_and_activate_dev_skill",
        lambda self, skill_id, **kwargs: activations.append(skill_id) or {"ok": True},
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )

    service._finalize_completed_session(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "webspace_id": "prompt-dev",
            "current_task_id": "task.1",
            "iteration": 1,
        }
    )

    assert saved[-1]["status"] == "failed"
    assert saved[-1]["completion_readiness"]["ok"] is False
    assert "Forge checkpoint failed" in saved[-1]["completion_readiness"]["error"]
    assert saved[-1]["last_failure"]["stage"] == "forge_checkpoint"
    assert activations == ["recipes_skill"]


def test_partial_checkpoint_cannot_be_reused_as_a_complete_project(tmp_path, monkeypatch):
    service = _service(tmp_path)
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    saved, checkpoint_calls = [], []
    primary = {"ok": True, "kind": "scenario", "name": "recipes", "package_digest": "sha256:primary", "commit": "revision"}
    monkeypatch.setattr(BuilderAutomationService, "_prepare_and_activate_dev_skill",
                        lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(BuilderAutomationService, "_checkpoint_completed_artifacts",
                        lambda *_a: checkpoint_calls.append(True) or [primary])
    monkeypatch.setattr(BuilderAutomationService, "_save_session", lambda _self, value: saved.append(dict(value)))
    monkeypatch.setattr(BuilderAutomationService, "_ensure_project_composition_checkpoint",
                        lambda *_a, **_kw: pytest.fail("Incomplete set must not reserve a release"))
    service._finalize_completed_session({"object_type": "scenario", "object_id": "recipes",
        "companion_skill_ids": ["recipes_skill"], "validation_scope": "owned_artifacts", "webspace_id": "prompt-dev",
        "current_task_id": "task.1", "iteration": 1, "reuse_confirmed_checkpoints": True,
        "completion_readiness": {"vcs_checkpoints": [primary]}})
    assert checkpoint_calls == [True]
    assert saved[-1]["status"] == "failed"
    assert saved[-1]["last_failure"]["stage"] == "forge_checkpoint"
    assert service.checkpoint_coverage(saved[-1])["missing_refs"] == ["skill:recipes_skill"]


@pytest.mark.parametrize("retry_interrupted_recovery", [False, True, "browser_environment"])
def test_completed_incomplete_checkpoint_offers_exact_model_free_coverage_recovery(tmp_path, monkeypatch, retry_interrupted_recovery):
    from adaos.services.builder.automation import _prefer_persisted_session

    service = _service(tmp_path)
    task_id = "task.validated"
    result = {"task_id": task_id, "commit_hash": "a" * 40}
    change = {"change_id": "CH-one", "issues": [{"issue_id": "I1", "title": "Search", "lane": "automation",
                                              "acceptance_criteria": ["Search returns results"]}]}
    primary = {"ok": True, "kind": "scenario", "name": "recipes", "package_digest": "sha256:primary", "commit": "revision"}
    session = {"session_id": "automation.scenario.recipes", "object_type": "scenario", "object_id": "recipes",
               "status": "completed", "current_task_id": task_id, "change_id": "forge-change",
               "companion_skill_ids": ["recipes_skill"], "validation_scope": "owned_artifacts",
               "last_result": result, "task": {"task_id": task_id, "status": "completed", "result": result,
                                               "realize_request": {"artifacts": {"change_set": change}}},
               "completion_readiness": {"task_id": task_id, "ok": True, "workflow_checkpoint": {"ok": True},
                                        "vcs_checkpoints": [primary]}}
    workflow = {"change": change, "automation": {"status": "completed", "head_task_id": task_id},
                "delivery": {"status": "checkpoint", "checkpoint_change_id": "forge-change",
                             "package_digest": "sha256:primary", "source_revision": "revision"}}
    if retry_interrupted_recovery:
        session.update(status="failed", complete_checkpoint_coverage=True,
            last_failure={"stage": "forge_checkpoint", "details": {"model_rerun_required": False}})
        session["completion_readiness"].update(ok=False)
    if retry_interrupted_recovery == "browser_environment":
        session["last_failure"] = {"stage": "browser_feedback"}
        session["completion_readiness"].update(vcs_checkpoints=[], browser_feedback={
            "fault_attribution": {"classification": "environment", "source_rewrite_authorized": False}})
        monkeypatch.setattr(BuilderAutomationService, "_coverage_recovery_receipts", lambda *_: [primary])
    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda *_: SimpleNamespace(describe=lambda *_: workflow))
    monkeypatch.setattr(BuilderAutomationService, "get_session", lambda *_: session)
    monkeypatch.setattr(BuilderAutomationService, "refresh_session", lambda _self, value: value)
    offer = service.retained_recovery_offer("scenario", "recipes")
    assert offer["command"] == "start_trial" and offer["model_policy"] == "forbid"
    assert offer["missing_refs"] == ["skill:recipes_skill"]
    assert service._reconcile_completed_workflow(session) is None
    saved, verified = [], []
    monkeypatch.setattr(BuilderAutomationService, "_verify_coverage_recovery_sources",
                        lambda _self, _s, refs: verified.extend(refs))
    monkeypatch.setattr(BuilderAutomationService, "_save_session", lambda _self, value: saved.append(dict(value)))
    monkeypatch.setattr(BuilderAutomationService, "_finalize_completed_session", lambda *_: None)
    monkeypatch.setattr(BuilderAutomationService, "project_session", lambda *_: {})
    service.reconcile_checkpoint(object_type="scenario", object_id="recipes", expected_retained_recovery=offer)
    assert verified == ["skill:recipes_skill"]
    assert saved[0]["complete_checkpoint_coverage"] is True
    assert saved[0]["status"] == "commit_ready"
    assert saved[0]["reconciliation_history"][-1]["mode"] == "complete_coverage"
    assert not _prefer_persisted_session(session, saved[0])
    assert service._reconcile_completed_workflow(saved[0]) is None


@pytest.mark.parametrize("matches", [True, False])
def test_lost_primary_receipt_is_recovered_only_from_matching_owner_checkpoint(tmp_path, monkeypatch, matches):
    from adaos.services.root import service as root_module
    from adaos.services import agent_context

    service = _service(tmp_path)
    session = {"object_type": "scenario", "object_id": "recipes", "current_task_id": "task.validated",
               "change_id": "change-exact", "complete_checkpoint_coverage": True,
               "companion_skill_ids": ["recipes_skill"], "completion_readiness": {"vcs_checkpoints": []}}
    workflow = {"automation": {"status": "completed", "head_task_id": "task.validated"},
                "delivery": {"status": "checkpoint", "checkpoint_change_id": "change-exact",
                             "source_revision": "commit-exact", "package_digest": "sha256:exact"}}
    record = SimpleNamespace(kind="scenario", artifact_id="recipes", change_ids=["change-exact"],
        source_ref=SimpleNamespace(revision="commit-exact"),
        package=SimpleNamespace(digest="sha256:exact" if matches else "sha256:other", version="0.1.2"), source_tree="tree-exact")
    verified = []
    publication = SimpleNamespace(load_pushed_source=lambda *_: record,
                                  verify_pushed_source_content=lambda *_: verified.append(True))
    monkeypatch.setattr(agent_context, "get_ctx", lambda: SimpleNamespace())
    monkeypatch.setattr(root_module, "RootDeveloperService", lambda **_kw: SimpleNamespace(
        _load_config=lambda: None, _artifact_publication_service=lambda *_a, **_kw: publication))
    receipts = service._coverage_recovery_receipts(session, workflow)
    if matches:
        assert verified == [True] and len(receipts) == 1
        assert receipts[0]["source_revision"] == "commit-exact"
        assert service.checkpoint_coverage(session, receipts)["missing_refs"] == ["skill:recipes_skill"]
    else:
        assert not receipts and not verified


def test_later_activation_failure_does_not_erase_confirmed_checkpoint_receipts(tmp_path, monkeypatch):
    service = _service(tmp_path)
    saved = []
    primary = {"ok": True, "kind": "scenario", "name": "recipes", "commit": "exact"}
    monkeypatch.setattr(BuilderAutomationService, "_prepare_and_activate_dev_skill",
                        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("runtime unavailable")))
    monkeypatch.setattr(BuilderAutomationService, "_save_session", lambda _self, value: saved.append(dict(value)))
    service._finalize_completed_session({"object_type": "scenario", "object_id": "recipes",
        "companion_skill_ids": ["recipes_skill"], "current_task_id": "task.1", "webspace_id": "desktop",
        "complete_checkpoint_coverage": True,
        "completion_readiness": {"task_id": "task.1", "vcs_checkpoints": [primary]}})
    assert saved[-1]["status"] == "failed"
    assert saved[-1]["completion_readiness"]["vcs_checkpoints"] == [primary]


def test_explicit_checkpoint_reconciliation_does_not_rerun_codex(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    failed = service.get_session("scenario", "recipes")
    assert failed is not None
    previous_change_id = failed["change_id"]
    failed["status"] = "failed"
    failed["completion_readiness"] = {
        "ok": False,
        "task_id": failed["current_task_id"],
        "vcs_checkpoints": [
            {
                "ok": False,
                "kind": "skill",
                "name": "recipes_skill",
                "error": "preflight",
            },
            {"ok": False, "kind": "scenario", "name": "recipes", "error": "preflight"},
        ],
    }
    failed["last_failure"] = {"stage": "forge_checkpoint", "message": "preflight"}
    service._save_session(failed)
    finalized: list[dict] = []

    def finalize(_service, session):
        finalized.append(dict(session))
        completed = dict(session)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not be submitted")
        ),
    )

    result = service.reconcile_checkpoint(object_type="scenario", object_id="recipes")

    assert result["ok"] is True
    assert result["change_id"] == previous_change_id
    assert finalized[0]["status"] == "commit_ready"
    assert finalized[0]["current_task_id"] == failed["current_task_id"]
    assert finalized[0]["reconciliation_history"][-1]["mode"] == "retry_exact"
    assert (
        finalized[0]["reconciliation_history"][-1]["previous_change_id"]
        == previous_change_id
    )


def test_checkpoint_repackage_advances_only_project_composition_without_codex(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    package_digest = "sha256:" + "a" * 64
    source_revision = "commit.validated"
    session = {
        "session_id": "automation.scenario.recipes",
        "object_type": "scenario",
        "object_id": "recipes",
        "status": "completed",
        "iteration": 2,
        "current_task_id": "task.validated",
        "links": {"project_ref": "project:recipes"},
        "completion_readiness": {
            "ok": True,
            "vcs_checkpoints": [
                {
                    "ok": True,
                    "kind": "scenario",
                    "name": "recipes",
                    "package_digest": package_digest,
                    "source_revision": source_revision,
                },
                {
                    "ok": True,
                    "kind": "skill",
                    "name": "recipes_skill",
                    "package_digest": "sha256:" + "b" * 64,
                    "source_revision": "commit.skill",
                },
            ],
        },
    }
    service._save_session(session)
    transitions: list[tuple[str, dict]] = []

    class _Workflow:
        @staticmethod
        def describe(*_args):
            return {
                "automation": {"status": "completed", "head_task_id": "task.validated"},
                "delivery": {
                    "status": "checkpoint",
                    "package_digest": package_digest,
                    "source_revision": source_revision,
                },
            }

        @staticmethod
        def transition(_kind, _object_id, action, **kwargs):
            transitions.append((action, dict(kwargs)))
            return {
                "workflow": {"delivery": {"status": "checkpoint", "version": "0.3.8"}}
            }

    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: _Workflow())
    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_project_composition_checkpoint",
        lambda self, value, *, checkpoints: {
            "ok": True,
            "version": "0.3.8",
            "change_id": value["change_id"],
            "checkpoint_count": len(checkpoints),
        },
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not be submitted")
        ),
    )

    result = service.repackage_checkpoint(
        object_type="scenario",
        object_id="recipes",
        publication_project_ref="project:recipes",
        actor="user:owner",
        idempotency_key="release-abi-v2",
        reason="Release normalization changed",
    )

    assert result["ok"] is True
    assert result["model_started"] is False
    assert result["receipt"]["version"] == "0.3.8"
    assert [item[0] for item in transitions] == [
        "candidate_stale",
        "automation_iteration_started",
        "automation_completed",
        "checkpoint_recorded",
    ]
    assert transitions[1][1]["metadata"]["reconciliation"] is True
    metadata = transitions[-1][1]["metadata"]
    assert metadata["package_digest"] == package_digest
    assert metadata["source_revision"] == source_revision
    assert metadata["version"] == "0.3.8"
    assert metadata["checkpoint_ref"] == "project:recipes"
    saved = service.get_session("scenario", "recipes")
    assert saved is not None
    assert saved["repackage_history"][-1]["operation_id"] == "release-abi-v2"


def test_checkpoint_repackage_recovers_rejected_trial_without_codex(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    package_digest = "sha256:" + "a" * 64
    source_revision = "commit.validated"
    service._save_session(
        {
            "session_id": "automation.scenario.recipes",
            "object_type": "scenario",
            "object_id": "recipes",
            "status": "completed",
            "iteration": 2,
            "current_task_id": "task.validated",
            "links": {"project_ref": "project:recipes"},
            "completion_readiness": {
                "ok": True,
                "vcs_checkpoints": [
                    {
                        "ok": True,
                        "kind": "scenario",
                        "name": "recipes",
                        "package_digest": package_digest,
                        "source_revision": source_revision,
                    }
                ],
            },
        }
    )
    transitions: list[tuple[str, dict]] = []

    class _Workflow:
        @staticmethod
        def describe(*_args):
            return {
                "automation": {
                    "status": "completed",
                    "head_task_id": "task.validated",
                },
                "delivery": {
                    "status": "rejected",
                    "candidate_id": "candidate.rejected",
                    "package_digest": "sha256:" + "c" * 64,
                    "release_digest": "sha256:" + "d" * 64,
                    "decided_at": "2026-09-24T07:53:54+00:00",
                },
            }

        @staticmethod
        def transition(_kind, _object_id, action, **kwargs):
            transitions.append((action, dict(kwargs)))
            return {
                "workflow": {
                    "delivery": {"status": "checkpoint", "version": "0.3.9"}
                }
            }

    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: _Workflow())
    monkeypatch.setattr(
        BuilderAutomationService,
        "_ensure_project_composition_checkpoint",
        lambda self, value, *, checkpoints: {
            "ok": True,
            "version": "0.3.9",
            "change_id": value["change_id"],
            "checkpoint_count": len(checkpoints),
        },
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not be submitted")
        ),
    )

    result = service.repackage_checkpoint(
        object_type="scenario",
        object_id="recipes",
        publication_project_ref="project:recipes",
        actor="user:owner",
        idempotency_key="rejected-trial-native-cbs",
        reason="Repackage after rejecting a platform-incomplete Trial",
    )

    assert result["ok"] is True
    assert result["model_started"] is False
    assert [item[0] for item in transitions] == [
        "automation_iteration_started",
        "automation_completed",
        "checkpoint_recorded",
    ]
    metadata = transitions[-1][1]["metadata"]
    assert metadata["package_digest"] == package_digest
    assert metadata["source_revision"] == source_revision


def test_checkpoint_reconciliation_reuses_change_id_for_partially_committed_pair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    service.start_from_execute(
        object_type="scenario",
        object_id="recipes",
        implementation_brief="Implement recipe search.",
        webspace_id="prompt-dev",
    )
    failed = service.get_session("scenario", "recipes")
    assert failed is not None
    previous_change_id = failed["change_id"]
    failed["status"] = "failed"
    failed["completion_readiness"] = {
        "ok": False,
        "task_id": failed["current_task_id"],
        "vcs_checkpoints": [
            {"ok": True, "kind": "skill", "name": "recipes_skill", "commit": "abc"},
            {"ok": False, "kind": "scenario", "name": "recipes", "error": "timeout"},
        ],
    }
    failed["last_failure"] = {"stage": "forge_checkpoint", "message": "timeout"}
    service._save_session(failed)
    finalized: list[dict] = []

    def finalize(_service, session):
        finalized.append(dict(session))
        completed = dict(session)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_submit",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not be submitted")
        ),
    )

    result = service.reconcile_checkpoint(object_type="scenario", object_id="recipes")

    assert result["ok"] is True
    assert result["change_id"] == previous_change_id
    assert finalized[0]["reconciliation_history"][-1]["mode"] == "resume_partial"


@pytest.mark.parametrize(
    "failure_stage,readiness_stage",
    [
        ("live_readiness", "materialization"),
        ("candidate_materialization", "candidate_materialization"),
        ("browser_feedback", "browser_feedback"),
        ("preview_restoration", "preview_restoration"),
        ("ui_materialization", "ui_materialization"),
        ("activation", "activation"),
        ("tests", "activation"),
    ],
)
@pytest.mark.parametrize("coverage", ["qualified", "unqualified"])
def test_validated_result_recovery_reuses_completed_task_after_live_readiness_failure(
    tmp_path: Path,
    monkeypatch,
    failure_stage,
    readiness_stage,
    coverage,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.1",
        "status": "failed",
        "task": {
            "task_id": "task.1",
            "status": "completed",
            "result": {"summary": "ready"},
        },
        "last_result": {"summary": "ready"},
        "last_failure": {"stage": failure_stage, "message": "preview failed"},
        "completion_readiness": {
            "ok": False,
            "task_id": "task.1",
            "stage": readiness_stage,
            "vcs_checkpoints": [{"ok": True, "kind": "scenario", "commit": "forge-1",
                                 **({"name": "recipes", "source_revision": "forge-1",
                                     "package_digest": "sha256:" + "1" * 64} if coverage == "qualified" else {})}],
        },
    }
    service._save_session(session)
    finalized: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        completed.pop("reuse_confirmed_checkpoints", None)
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not run")
    )

    result = service.recover_validated_result(
        object_type="scenario", object_id="recipes"
    )

    assert result["ok"] is True
    assert result["worker"]["reused_validated_result"] is True
    assert finalized[0]["status"] == "commit_ready"
    assert finalized[0].get("reuse_confirmed_checkpoints", False) is (coverage == "qualified")


def test_background_validated_recovery_acknowledges_before_finalization(tmp_path, monkeypatch):
    service = _service(tmp_path)
    service.background = True
    session = {"session_id": "automation.scenario.recipes", "object_type": "scenario", "object_id": "recipes", "current_task_id": "task.retained",
               "status": "failed", "task": {"status": "completed"}, "last_result": {"summary": "validated"},
               "last_failure": {"stage": "candidate_materialization", "message": "owner unavailable"}}
    service._save_session(session)
    monkeypatch.setattr(BuilderAutomationService, "refresh_session", lambda self, value: dict(value))
    launches = []
    monkeypatch.setattr(BuilderAutomationService, "_launch_worker", lambda self, identity, **kw: launches.append((identity, kw)))
    monkeypatch.setattr(BuilderAutomationService, "_finalize_completed_session", lambda *args: pytest.fail("HTTP request must not finalize"))
    service.worker_factory = lambda: pytest.fail("recovery must not run a model")
    result = service.recover_validated_result(object_type="scenario", object_id="recipes")
    assert result["ok"] and result["status"] == "automation_recovery_queued"
    assert result["recovered"] is False and result["model_started"] is False
    assert launches == [(result["session"]["session_id"], {"recovery_only": True})]
    assert "last_failure" not in result["session"]
    assert result["session"]["recovery_history"][0]["failure"]["message"] == "owner unavailable"
    assert result["session"]["current_task_id"] == "task.retained"


def test_validated_result_recovery_binds_attended_permission_decision_without_codex(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    package_digest = "sha256:" + "4" * 64
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "change_id": "change-1",
        "current_task_id": "task.1",
        "status": "failed",
        "task": {"task_id": "task.1", "status": "completed"},
        "last_result": {"summary": "ready"},
        "last_failure": {
            "stage": "trial_projection",
            "message": "explicit permission decision required",
        },
        "completion_readiness": {
            "ok": False,
            "task_id": "task.1",
            "stage": "trial_projection",
        },
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda self: SimpleNamespace(
            describe=lambda *_: {
                "delivery": {
                    "status": "checkpoint",
                    "package_digest": package_digest,
                    "source_revision": "forge-1",
                }
            }
        ),
    )
    finalized: list[dict] = []

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not run")
    )

    result = service.recover_validated_result(
        object_type="scenario",
        object_id="recipes",
        permission_decision={
            "approved": True,
            "actor": "user:owner",
            "actor_type": "user",
            "approval_id": "pending-action:pa.1",
            "task_id": "task.1",
            "package_digest": package_digest,
        },
    )

    assert result["ok"] is True
    assert finalized[0]["trial_permission_decision"]["approval_id"] == (
        "pending-action:pa.1"
    )
    assert finalized[0]["trial_permission_decision"]["source_revision"] == "forge-1"


def test_validated_result_recovery_records_missing_workflow_checkpoint_without_rerunning_codex(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "change_id": "change-1",
        "current_task_id": "task.1",
        "status": "completed",
        "task": {"task_id": "task.1", "status": "completed"},
        "last_result": {"summary": "ready"},
        "completion_readiness": {
            "ok": True,
            "task_id": "task.1",
            "vcs_checkpoints": [
                {
                    "ok": True,
                    "kind": "scenario",
                    "name": "recipes",
                    "commit": "forge-1",
                    "package_digest": "sha256:" + "1" * 64,
                    "source_revision": "forge-1",
                }
            ],
        },
    }
    service._save_session(session)
    finalized: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        completed.pop("reuse_confirmed_checkpoints", None)
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not run")
    )

    result = service.recover_validated_result(
        object_type="scenario", object_id="recipes"
    )

    assert result["ok"] is True
    assert result["worker"]["reused_validated_result"] is True
    assert result["worker"]["recovery_stage"] == "workflow_checkpoint"
    assert finalized[0]["status"] == "commit_ready"
    assert finalized[0]["reuse_confirmed_checkpoints"] is True


@pytest.mark.parametrize("failure_stage", ["snapshot", "project_checkpoint"])
def test_validated_result_recovery_retries_snapshot_without_rerunning_codex(
    tmp_path: Path,
    monkeypatch,
    failure_stage: str,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.snapshot",
        "status": "failed",
        "task": {
            "task_id": "task.snapshot",
            "status": "completed",
            "result": {"summary": "validated"},
        },
        "last_result": {"summary": "validated"},
        "last_failure": {
            "stage": failure_stage,
            "message": "project-owned UI was not resolved",
        },
        "completion_readiness": {
            "ok": False,
            "task_id": "task.snapshot",
            "stage": failure_stage,
            "vcs_checkpoints": [],
        },
    }
    service._save_session(session)
    finalized: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService,
        "refresh_session",
        lambda self, value: dict(value),
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService,
        "_finalize_completed_session",
        finalize,
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not run")
    )

    result = service.recover_validated_result(
        object_type="scenario",
        object_id="recipes",
    )

    assert result["ok"] is True
    assert result["worker"]["reused_validated_result"] is True
    assert result["worker"]["recovery_stage"] == failure_stage
    assert finalized[0]["status"] == "commit_ready"
    assert "reuse_confirmed_checkpoints" not in finalized[0]


def test_validated_result_recovery_resumes_interrupted_finalization_without_codex(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.interrupted",
        "finalizing_task_id": "task.interrupted",
        "status": "commit_ready",
        "task": {
            "task_id": "task.interrupted",
            "status": "completed",
            "result": {"summary": "validated"},
        },
        "last_result": {"summary": "validated"},
        "completion_readiness": {
            "ok": False,
            "task_id": "task.interrupted",
            "stage": "aprobation_activation",
            "vcs_checkpoints": [
                {
                    "ok": True,
                    "kind": "scenario",
                    "name": "recipes",
                    "commit": "forge-1",
                    "package_digest": "sha256:" + "1" * 64,
                    "source_revision": "forge-1",
                }
            ],
        },
    }
    service._save_session(session)
    finalized: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        completed.pop("reuse_confirmed_checkpoints", None)
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not run")
    )

    result = service.recover_validated_result(
        object_type="scenario",
        object_id="recipes",
    )

    assert result["ok"] is True
    assert result["worker"]["recovery_stage"] == "interrupted_finalization"
    assert result["worker"]["reused_validated_result"] is True
    assert finalized[0]["reuse_confirmed_checkpoints"] is True


def test_validated_result_recovery_rebinds_checkpoint_after_unknown_trial_reconciliation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "skill",
        "object_id": "experiment_skill",
        "change_id": "change-1",
        "current_task_id": "task.1",
        "status": "completed",
        "task": {"task_id": "task.1", "status": "completed"},
        "last_result": {"summary": "ready"},
        "completion_readiness": {
            "ok": True,
            "task_id": "task.1",
            "vcs_checkpoints": [
                {
                    "ok": True,
                    "kind": "skill",
                    "name": "experiment_skill",
                    "commit": "forge-1",
                    "package_digest": "sha256:" + "1" * 64,
                    "source_revision": "forge-1",
                    "version": "0.1.1",
                }
            ],
            "workflow_checkpoint": {"ok": True, "generation": 8},
        },
    }
    service._save_session(session)
    finalized: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "_workflow",
        lambda _self: SimpleNamespace(
            describe=lambda *_args: {
                "automation": {"status": "completed", "head_task_id": "task.1"},
                "delivery": {
                    "status": "idle",
                    "reconciled_at": "2026-08-21T06:00:00+00:00",
                    "checkpoint_change_id": "change-1",
                    "package_digest": "sha256:" + "1" * 64,
                    "source_revision": "forge-1",
                },
            }
        ),
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        completed.pop("reuse_confirmed_checkpoints", None)
        completed.pop("rebind_confirmed_checkpoint", None)
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not run")
    )

    result = service.recover_validated_result(
        object_type="skill",
        object_id="experiment_skill",
    )

    assert result["ok"] is True
    assert result["worker"]["reused_validated_result"] is True
    assert result["worker"]["recovery_stage"] == "trial_checkpoint_rebind"
    assert finalized[0]["status"] == "commit_ready"
    assert finalized[0]["reuse_confirmed_checkpoints"] is True
    assert finalized[0]["rebind_confirmed_checkpoint"] is True


def test_refresh_restores_recovered_return_to_prototype_transition(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.prototype",
        "status": "failed",
        "last_failure": {"message": "worker failed before finalization"},
    }
    task = {
        "task_id": "task.prototype",
        "status": "completed",
        "updated_at": "2026-07-28T12:00:00+00:00",
        "realize_request": {
            "artifacts": {"workflow_transition": "return_to_prototype"},
        },
        "result": {"summary": "Safe prototype recovered."},
    }
    monkeypatch.setattr(
        type(service.factory),
        "read_task",
        lambda _self, _task_id: task,
    )

    refreshed = service.refresh_session(session)

    assert refreshed["status"] == "completed"
    assert refreshed["pending_workflow_transition"] == "return_to_prototype"
    assert refreshed["last_result"]["summary"] == "Safe prototype recovered."


def test_refresh_reports_structured_edit_zero_usage_on_first_terminal_projection(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []
    service.codex_usage_reporter = lambda event: (
        calls.append(dict(event))
        or {
            "ok": True,
            "duplicate": False,
            "event": {"event_id": "codex_usage_first_terminal_zero"},
        }
    )
    session = {
        "session_id": "automation.skill.demo",
        "object_type": "skill",
        "object_id": "demo",
        "current_task_id": "task.structured.first",
        "status": "in_progress",
    }
    task = {
        "task_id": "task.structured.first",
        "status": "completed",
        "updated_at": "2026-09-01T18:00:00+00:00",
        "result": {
            "summary": "Applied structured edit.",
            "execution_strategy": "structured_edits",
            "provenance": {"execution_strategy": "structured_edits"},
        },
    }
    monkeypatch.setattr(
        type(service.factory), "read_task", lambda _self, _task_id: task
    )

    refreshed = service.refresh_session(session)

    assert refreshed["codex_usage_accounting"]["status"] == "reported"
    assert refreshed["codex_usage_accounting"]["total_tokens"] == 0
    assert refreshed["codex_usage_accounting"]["root_event_id"] == (
        "codex_usage_first_terminal_zero"
    )
    assert len(calls) == 1


def test_validated_result_recovery_finalizes_recovered_workflow_transition(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.prototype",
        "status": "completed",
        "task": {"task_id": "task.prototype", "status": "completed"},
        "last_result": {"summary": "Safe prototype recovered."},
        "pending_workflow_transition": "return_to_prototype",
    }
    service._save_session(session)
    finalized: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        completed.pop("pending_workflow_transition", None)
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not run")
    )

    result = service.recover_validated_result(
        object_type="scenario", object_id="recipes"
    )

    assert result["ok"] is True
    assert result["worker"]["recovery_stage"] == "workflow_transition"
    assert finalized[0]["status"] == "commit_ready"
    assert finalized[0]["pending_workflow_transition"] == "return_to_prototype"


def test_validated_result_recovery_finalizes_externally_repaired_task(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "skill",
        "object_id": "builder_sdk_control_skill",
        "current_task_id": "task.repaired",
        "status": "completed",
        "task": {"task_id": "task.repaired", "status": "completed"},
        "last_result": {"summary": "Preserved worktree repaired and validated."},
    }
    service._save_session(session)
    finalized: list[dict] = []
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not rerun")
    )

    result = service.recover_validated_result(
        object_type="skill",
        object_id="builder_sdk_control_skill",
    )

    assert result["ok"] is True
    assert result["worker"]["reused_validated_result"] is True
    assert result["worker"]["recovery_stage"] == "validated_activation"
    assert finalized[0]["status"] == "commit_ready"
    assert "reuse_confirmed_checkpoints" not in finalized[0]


def test_validated_result_recovery_rewinds_unstarted_browser_feedback_repair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    source_task = {
        "task_id": "task.validated",
        "status": "completed",
        "updated_at": "2026-09-20T17:10:00+00:00",
        "result": {"summary": "Validated candidate."},
    }
    cancelled_task = {
        "task_id": "task.false-repair",
        "status": "cancelled",
        "attempts": 0,
        "updated_at": "2026-09-20T17:20:00+00:00",
    }
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.false-repair",
        "status": "cancelled",
        "iteration": 5,
        "task": cancelled_task,
        "task_history": ["task.validated", "task.false-repair"],
        "browser_feedback_repair_count": 1,
        "pending_browser_feedback": {"ok": False, "receipt_digest": "sha256:1"},
        "completion_history": [
            {
                "task_id": "task.validated",
                "iteration": 4,
                "browser_feedback_repair": {"status": "queued", "attempt": 1},
            }
        ],
    }
    service._save_session(session)
    finalized: list[dict] = []

    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        type(service.factory),
        "read_task",
        lambda _self, task_id: (
            source_task if task_id == "task.validated" else cancelled_task
        ),
    )

    def finalize(_service, value):
        finalized.append(dict(value))
        completed = dict(value)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not rerun")
    )

    result = service.recover_validated_result(
        object_type="scenario", object_id="recipes"
    )

    assert result["ok"] is True
    assert result["worker"]["recovery_stage"] == "validated_activation"
    assert finalized[0]["current_task_id"] == "task.validated"
    assert finalized[0]["iteration"] == 4
    assert finalized[0]["task_history"] == [
        "task.validated",
        "task.false-repair",
    ]
    assert finalized[0]["cancelled_repair_recovery_history"][-1] == {
        "schema": "adaos.builder.cancelled_repair_recovery.v1",
        "cancelled_task_id": "task.false-repair",
        "source_task_id": "task.validated",
        "reason": "unstarted_browser_feedback_repair_cancelled",
        "recovered_at": finalized[0]["cancelled_repair_recovery_history"][-1][
            "recovered_at"
        ],
    }


def test_validated_result_recovery_rewinds_clean_started_browser_feedback_repair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    source_task = {
        "task_id": "task.validated",
        "status": "completed",
        "updated_at": "2026-09-20T17:10:00+00:00",
        "result": {"summary": "Validated candidate."},
    }
    cancelled_task = {
        "task_id": "task.clean-repair",
        "status": "cancelled",
        "attempts": 1,
        "updated_at": "2026-09-20T17:20:00+00:00",
    }
    workspace = tmp_path / "runs" / "task.clean-repair" / "workspace"
    workspace.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.clean-repair",
        "status": "cancelled",
        "iteration": 5,
        "task": cancelled_task,
        "task_history": ["task.validated", "task.clean-repair"],
        "browser_feedback_repair_count": 1,
        "pending_browser_feedback": {"ok": False, "receipt_digest": "sha256:1"},
        "completion_history": [
            {
                "task_id": "task.validated",
                "iteration": 4,
                "browser_feedback_repair": {"status": "queued", "attempt": 1},
            }
        ],
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        type(service.factory),
        "read_task",
        lambda _self, task_id: (
            source_task if task_id == "task.validated" else cancelled_task
        ),
    )

    def finalize(_service, value):
        completed = dict(value)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not rerun")
    )

    result = service.recover_validated_result(
        object_type="scenario", object_id="recipes"
    )

    recovery = result["session"]["cancelled_repair_recovery_history"][-1]
    assert result["ok"] is True
    assert result["worker"]["recovery_stage"] == "validated_activation"
    assert result["session"]["current_task_id"] == "task.validated"
    assert recovery["cancelled_task_id"] == "task.clean-repair"
    assert recovery["reason"] == "clean_started_browser_feedback_repair_cancelled"


def test_validated_result_recovery_rewinds_clean_platform_feedback_browser_repair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    source_task = {
        "task_id": "task.validated",
        "status": "completed",
        "updated_at": "2026-09-20T17:10:00+00:00",
        "result": {"summary": "Validated candidate."},
    }
    feedback_task = {
        "task_id": "task.platform-feedback",
        "status": "failed",
        "attempts": 1,
        "updated_at": "2026-09-20T17:20:00+00:00",
    }
    workspace = tmp_path / "runs" / "task.platform-feedback" / "workspace"
    workspace.mkdir(parents=True)
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.platform-feedback",
        "status": "failed",
        "iteration": 5,
        "task": feedback_task,
        "task_history": ["task.validated", "task.platform-feedback"],
        "browser_feedback_repair_count": 1,
        "pending_browser_feedback": {"ok": False, "receipt_digest": "sha256:1"},
        "last_failure": {
            "stage": "development_feedback",
            "failure_class": "capability_blocked",
        },
        "completion_history": [
            {
                "task_id": "task.validated",
                "iteration": 4,
                "browser_feedback_repair": {"status": "queued", "attempt": 1},
            }
        ],
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        type(service.factory),
        "read_task",
        lambda _self, task_id: (
            source_task if task_id == "task.validated" else feedback_task
        ),
    )

    def finalize(_service, value):
        completed = dict(value)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not rerun")
    )

    result = service.recover_validated_result(
        object_type="scenario", object_id="recipes"
    )

    recovery = result["session"]["cancelled_repair_recovery_history"][-1]
    assert result["ok"] is True
    assert result["worker"]["recovery_stage"] == "validated_activation"
    assert result["session"]["current_task_id"] == "task.validated"
    assert recovery["cancelled_task_id"] == "task.platform-feedback"
    assert recovery["reason"] == "clean_platform_feedback_browser_repair_resolved"


@pytest.mark.parametrize("failure", [
    {"stage": "development_feedback", "failure_class": "capability_blocked"},
    {"stage": "workspace_preparing", "failure_class": "platform_failure"},
    {"stage": "model_execution", "failure_class": "platform_failure"},
])
def test_validated_result_recovery_skips_repeated_clean_platform_feedback_repairs(
    tmp_path: Path,
    monkeypatch,
    failure: dict,
) -> None:
    service = _service(tmp_path)
    source_task = {
        "task_id": "task.validated",
        "status": "completed",
        "updated_at": "2026-09-20T17:10:00+00:00",
        "result": {"summary": "Validated candidate."},
    }
    first_feedback = {
        "task_id": "task.platform-feedback-1",
        "status": "failed",
        "attempts": 1,
        "failure_history": [dict(failure)],
    }
    second_feedback = {
        "task_id": "task.platform-feedback-2",
        "status": "failed",
        "attempts": 1,
    }
    for task_id in (first_feedback["task_id"], second_feedback["task_id"]):
        workspace = tmp_path / "runs" / task_id / "workspace"
        workspace.mkdir(parents=True)
        subprocess.run(
            ["git", "init"], cwd=workspace, check=True, capture_output=True
        )
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": second_feedback["task_id"],
        "status": "failed",
        "iteration": 6,
        "task": second_feedback,
        "task_history": [
            source_task["task_id"],
            first_feedback["task_id"],
            second_feedback["task_id"],
        ],
        "browser_feedback_repair_count": 2,
        "pending_browser_feedback": {"ok": False, "receipt_digest": "sha256:1"},
        "last_failure": dict(failure),
        "completion_history": [
            {
                "task_id": source_task["task_id"],
                "iteration": 4,
                "browser_feedback_repair": {"status": "queued", "attempt": 1},
            }
        ],
    }
    service._save_session(session)
    tasks = {
        item["task_id"]: item
        for item in (source_task, first_feedback, second_feedback)
    }
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )
    monkeypatch.setattr(
        type(service.factory),
        "read_task",
        lambda _self, task_id: tasks[task_id],
    )

    def finalize(_service, value):
        completed = dict(value)
        completed["status"] = "completed"
        _service._save_session(completed)

    monkeypatch.setattr(
        BuilderAutomationService, "_finalize_completed_session", finalize
    )
    service.worker_factory = lambda: (_ for _ in ()).throw(
        AssertionError("worker must not rerun")
    )

    result = service.recover_validated_result(
        object_type="scenario", object_id="recipes"
    )

    recovery = result["session"]["cancelled_repair_recovery_history"][-1]
    assert result["ok"] is True
    assert result["session"]["current_task_id"] == source_task["task_id"]
    assert recovery["skipped_repair_task_ids"] == [
        first_feedback["task_id"],
        second_feedback["task_id"],
    ]


@pytest.mark.parametrize(
    "attempts,pending,workspace_change",
    [(1, {"ok": False}, True), (1, {"ok": False}, False), (0, None, False)],
)
def test_validated_result_recovery_does_not_rewind_ambiguous_cancelled_task(
    tmp_path: Path,
    monkeypatch,
    attempts: int,
    pending: dict | None,
    workspace_change: bool,
) -> None:
    service = _service(tmp_path)
    if attempts and workspace_change:
        workspace = tmp_path / "runs" / "task.cancelled" / "workspace"
        workspace.mkdir(parents=True)
        subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
        (workspace / "changed.txt").write_text("changed", encoding="utf-8")
    session = {
        "object_type": "scenario",
        "object_id": "recipes",
        "current_task_id": "task.cancelled",
        "status": "cancelled",
        "task": {
            "task_id": "task.cancelled",
            "status": "cancelled",
            "attempts": attempts,
        },
        "task_history": ["task.validated", "task.cancelled"],
        "browser_feedback_repair_count": 1,
        "pending_browser_feedback": pending,
        "completion_history": [
            {
                "task_id": "task.validated",
                "iteration": 1,
                "browser_feedback_repair": {"status": "queued"},
            }
        ],
    }
    service._save_session(session)
    monkeypatch.setattr(
        BuilderAutomationService, "refresh_session", lambda self, value: dict(value)
    )

    with pytest.raises(
        ValueError,
        match="validated result recovery requires a failed Automation task",
    ):
        service.recover_validated_result(object_type="scenario", object_id="recipes")


def test_automation_checkpoints_scenario_and_companion_skill_with_result_summary(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []

    class _Workspace:
        @classmethod
        def from_context(cls):
            return cls()

        def checkpoint_artifact(self, **kwargs):
            calls.append(dict(kwargs))
            return {
                "ok": True,
                "kind": kwargs["kind"],
                "name": kwargs["artifact_id"],
                "commit": f"{kwargs['kind']}-sha",
            }

    import adaos.services.builder.workspace as workspace

    monkeypatch.setattr(workspace, "BuilderWorkspaceService", _Workspace)

    checkpoints = service._checkpoint_completed_artifacts(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "last_result": {
                "summary": "Implemented recipe filters and details.",
                "changed_paths": [
                    "skills/recipes_skill/handlers/main.py",
                    "scenarios/recipes/webui.json",
                ],
            },
        }
    )

    assert calls == [
        {
            "kind": "skill",
            "artifact_id": "recipes_skill",
            "message": "Implemented recipe filters and details.",
        },
        {
            "kind": "scenario",
            "artifact_id": "recipes",
            "message": "Implemented recipe filters and details.",
        },
    ]
    assert [item["commit"] for item in checkpoints] == ["skill-sha", "scenario-sha"]


def test_automation_does_not_checkpoint_unchanged_companion_skill(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []

    class _Workspace:
        @classmethod
        def from_context(cls):
            return cls()

        def checkpoint_artifact(self, **kwargs):
            calls.append(dict(kwargs))
            return {"ok": True, "kind": kwargs["kind"], "name": kwargs["artifact_id"]}

    import adaos.services.builder.workspace as workspace

    monkeypatch.setattr(workspace, "BuilderWorkspaceService", _Workspace)

    checkpoints = service._checkpoint_completed_artifacts(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "last_result": {
                "summary": "Aligned derived scenario projections.",
                "changed_paths": [
                    ".adaos/tasks/task.1/result.json",
                    "scenarios/recipes/scenario.json",
                    "scenarios/recipes/webui.json",
                ],
            },
        }
    )

    assert calls == [
        {
            "kind": "scenario",
            "artifact_id": "recipes",
            "message": "Aligned derived scenario projections.",
        }
    ]
    assert checkpoints == [{"ok": True, "kind": "scenario", "name": "recipes"}]


def test_skill_ui_correction_checkpoints_authorized_scenario(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []

    class _Workspace:
        @classmethod
        def from_context(cls):
            return cls()

        def checkpoint_artifact(self, **kwargs):
            calls.append(dict(kwargs))
            return {"ok": True, "kind": kwargs["kind"], "name": kwargs["artifact_id"]}

    import adaos.services.builder.workspace as workspace

    monkeypatch.setattr(workspace, "BuilderWorkspaceService", _Workspace)

    checkpoints = service._checkpoint_completed_artifacts(
        {
            "object_type": "skill",
            "object_id": "recipes_control_skill",
            "ui_change_authorization": {"project_id": "recipes"},
            "last_result": {
                "summary": "Applied an authorized application UI correction.",
                "changed_paths": ["scenarios/recipes/webui.json"],
            },
        }
    )

    assert [(item["kind"], item["artifact_id"]) for item in calls] == [
        ("skill", "recipes_control_skill"),
        ("scenario", "recipes"),
    ]
    assert [(item["kind"], item["name"]) for item in checkpoints] == [
        ("skill", "recipes_control_skill"),
        ("scenario", "recipes"),
    ]


def test_owned_artifact_validation_checkpoints_complete_application_slice(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []

    class _Workspace:
        @classmethod
        def from_context(cls):
            return cls()

        def checkpoint_artifact(self, **kwargs):
            calls.append(dict(kwargs))
            return {"ok": True, "kind": kwargs["kind"], "name": kwargs["artifact_id"]}

    import adaos.services.builder.workspace as workspace

    monkeypatch.setattr(workspace, "BuilderWorkspaceService", _Workspace)

    checkpoints = service._checkpoint_completed_artifacts(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "validation_scope": "owned_artifacts",
            "last_result": {
                "summary": "Revalidated the unchanged application release.",
                "changed_paths": [],
                "no_source_change": True,
            },
        }
    )

    assert [(item["kind"], item["artifact_id"]) for item in calls] == [
        ("skill", "recipes_skill"),
        ("scenario", "recipes"),
    ]
    assert [(item["kind"], item["name"]) for item in checkpoints] == [
        ("skill", "recipes_skill"),
        ("scenario", "recipes"),
    ]


def test_validation_only_checkpoints_artifact_guarded_before_worker_run(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []

    class _Workspace:
        @classmethod
        def from_context(cls):
            return cls()

        def checkpoint_artifact(self, **kwargs):
            calls.append(dict(kwargs))
            return {"ok": True, "kind": kwargs["kind"], "name": kwargs["artifact_id"]}

    import adaos.services.builder.workspace as workspace

    monkeypatch.setattr(workspace, "BuilderWorkspaceService", _Workspace)

    checkpoints = service._checkpoint_completed_artifacts(
        {
            "object_type": "skill",
            "object_id": "subscription_status_skill",
            "last_result": {
                "summary": "Validated the prepared subscription projection.",
                "changed_paths": [],
                "no_source_change": True,
                "execution_strategy": "validation_only",
                "provenance": {
                    "execution_strategy": "validation_only",
                    "validation_only": {
                        "guarded_paths": [
                            "skills/subscription_status_skill/handlers/main.py",
                            "skills/subscription_status_skill/webui.json",
                        ]
                    },
                },
            },
        }
    )

    assert calls == [
        {
            "kind": "skill",
            "artifact_id": "subscription_status_skill",
            "message": "Validated the prepared subscription projection.",
        }
    ]
    assert checkpoints == [
        {"ok": True, "kind": "skill", "name": "subscription_status_skill"}
    ]


def test_validation_only_marks_guarded_companion_skill_for_runtime_overlay(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    session = {
        "object_type": "skill",
        "object_id": "subscription_status_skill",
        "companion_skill_ids": ["subscription_status_skill"],
        "last_result": {
            "changed_paths": [],
            "no_source_change": True,
            "execution_strategy": "validation_only",
            "provenance": {
                "execution_strategy": "validation_only",
                "validation_only": {
                    "guarded_paths": [
                        "skills/subscription_status_skill/handlers/main.py",
                        "skills/subscription_status_skill/webui.json",
                    ]
                },
            },
        },
    }

    assert service._session_changed_companion_skill_ids(session) == [
        "subscription_status_skill"
    ]


def test_automation_checkpoints_primary_scenario_when_only_companion_skill_changed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []

    class _Workspace:
        @classmethod
        def from_context(cls):
            return cls()

        def checkpoint_artifact(self, **kwargs):
            calls.append(dict(kwargs))
            return {"ok": True, "kind": kwargs["kind"], "name": kwargs["artifact_id"]}

    import adaos.services.builder.workspace as workspace

    monkeypatch.setattr(workspace, "BuilderWorkspaceService", _Workspace)

    checkpoints = service._checkpoint_completed_artifacts(
        {
            "object_type": "scenario",
            "object_id": "recipes",
            "companion_skill_ids": ["recipes_skill"],
            "last_result": {
                "summary": "Implemented the scenario dependency in its companion skill.",
                "changed_paths": ["skills/recipes_skill/handlers/main.py"],
            },
        }
    )

    assert [(item["kind"], item["artifact_id"]) for item in calls] == [
        ("skill", "recipes_skill"),
        ("scenario", "recipes"),
    ]
    assert [(item["kind"], item["name"]) for item in checkpoints] == [
        ("skill", "recipes_skill"),
        ("scenario", "recipes"),
    ]


def test_automation_checkpoints_primary_scenario_when_project_manifest_changed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = _service(tmp_path)
    calls: list[dict] = []

    class _Workspace:
        @classmethod
        def from_context(cls):
            return cls()

        def checkpoint_artifact(self, **kwargs):
            calls.append(dict(kwargs))
            return {"ok": True, "kind": kwargs["kind"], "name": kwargs["artifact_id"]}

    import adaos.services.builder.workspace as workspace

    monkeypatch.setattr(workspace, "BuilderWorkspaceService", _Workspace)

    checkpoints = service._checkpoint_completed_artifacts(
        {
            "object_type": "scenario",
            "object_id": "companion_console",
            "links": {"project_ref": "project:companion_console"},
            "last_result": {
                "summary": "Pinned the consumed provider dependency.",
                "changed_paths": [
                    "projects/companion_console/project.yaml",
                    "projects/companion_console/tests/test_application_contract.py",
                ],
            },
        }
    )

    assert calls == [
        {
            "kind": "scenario",
            "artifact_id": "companion_console",
            "message": "Pinned the consumed provider dependency.",
        }
    ]
    assert checkpoints == [
        {"ok": True, "kind": "scenario", "name": "companion_console"}
    ]
def test_worker_phase_notices_include_failure_and_skip_unchanged_state(tmp_path, monkeypatch):
    service = _service(tmp_path)
    notices = []
    monkeypatch.setattr(BuilderAutomationService, '_publish_lifecycle_notification',
                        lambda self, session, **kwargs: notices.append(kwargs) or True)
    session = {'object_id': 'recipes', 'current_task_id': 'task.1', 'status': 'in_progress'}
    service._notify_execution_state_change(session, {'current_task_id': 'task.1', 'status': 'workspace_preparing'})
    service._notify_execution_state_change(session, dict(session))
    failed = {**session, 'status': 'failed', 'progress': {'message': 'Required Image Edit contract is unavailable'}}
    service._notify_execution_state_change(failed, session)
    assert len(notices) == 2
    assert notices[0]['status'] == 'phase.in_progress'
    assert notices[1]['status'].startswith('phase.failed.')
    assert 'Required Image Edit contract is unavailable' in notices[1]['message']


def test_meaningful_progress_in_same_phase_has_distinct_stable_conversation_identity(tmp_path, monkeypatch):
    service = _service(tmp_path)
    notices = []
    monkeypatch.setattr(BuilderAutomationService, '_publish_lifecycle_notification',
                        lambda self, session, **kwargs: notices.append(kwargs) or True)
    old = {'object_id': 'recipes', 'current_task_id': 'task.1', 'status': 'in_progress',
           'progress': {'message': 'Начал реализацию 👩🏽‍💻'}}
    new = {**old, 'progress': {'message': 'Исправляю проверенную ошибку 👩🏽‍💻'}}
    service._notify_execution_state_change(old, None)
    service._notify_execution_state_change(new, old)
    service._notify_execution_state_change(new, {**new, 'updated_at': 'restart-read'})
    assert len(notices) == 2 and notices[0]['status'] != notices[1]['status']
    service._notify_execution_state_change(new, None)  # Durable canonical event will deduplicate the same key.
    assert notices[2]['status'] == notices[1]['status']
