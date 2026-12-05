from __future__ import annotations

import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from adaos.services.builder import BuilderWorkspaceService
from adaos.services.context_control import ContextControlService
from adaos.services.skill_factory import (
    REALIZE_REQUEST_SCHEMA,
    SkillFactoryService,
    _task_mcp_context_query,
)


def _builder_service(tmp_path: Path) -> BuilderWorkspaceService:
    workspace = tmp_path / "workspace"
    dev_skills = tmp_path / "dev" / "test-subnet" / "skills"
    dev_scenarios = tmp_path / "dev" / "test-subnet" / "scenarios"

    class _DeveloperService:
        def _create(self, kind: str, name: str, template: str | None):
            package_root = Path(__file__).resolve().parents[1] / "src" / "adaos"
            source = package_root / ("skills_templates" if kind == "skill" else "scenario_templates") / str(template)
            target = (dev_skills if kind == "skill" else dev_scenarios) / name
            shutil.copytree(source, target)
            return SimpleNamespace(path=target, name=name)

        def create_skill(self, name: str, template: str | None = None):
            return self._create("skill", name, template or "skill_default")

        def create_scenario(self, name: str, template: str | None = None):
            return self._create("scenario", name, template or "scenario_default")

    return BuilderWorkspaceService(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        workspace_root=workspace,
        skills_root=workspace / "skills",
        scenarios_root=workspace / "scenarios",
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        developer_service=_DeveloperService(),
    )


def _dev_result(
    *,
    task_id: str,
    assignment: dict,
    node_id: str,
    commit_hash: str = "abc123",
    changed_paths: list[str],
    dependency_changes: list[dict] | None = None,
) -> dict:
    evidence_paths = assignment["evidence"]["expected_paths"]
    evidence_artifacts = [
        {
            "kind": kind,
            "logical_path": evidence_paths[kind],
            "digest": "sha256:" + token * 64,
            "size_bytes": 1,
            "media_type": "application/json" if kind != "changed_files" else "text/plain",
        }
        for kind, token in zip(
            ("result", "test_report", "changed_files", "provenance"),
            ("1", "2", "3", "4"),
        )
    ]
    return {
        "task_id": task_id,
        "node_id": node_id,
        "status": "completed",
        "commit_hash": commit_hash,
        "branch": assignment["forge"]["branch"],
        "changed_paths": list(changed_paths),
        "tests": {"status": "passed", "command": "pytest"},
        "provenance": {
            "runner_version": "pytest-runner/1.0",
            "image_digest": "sha256:test-image",
            "instruction_packet_hash": "sha256:test-instructions",
            "dependency_changes": dependency_changes or [],
        },
        "evidence": {
            "schema": "adaos.skill_factory.task_evidence_manifest.v1",
            "storage": "worker_task_envelope",
            "artifacts": evidence_artifacts,
        },
    }


def test_skill_factory_queue_assigns_and_accepts_valid_result(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    submitted = service.submit_realize_request(
        {
            "user_subnet_id": "subnet-test",
            "target": {"type": "skill", "id": "shopping_list"},
            "source": {"type": "builder", "text": "Build a local shopping list skill."},
        }
    )
    task = submitted["task"]
    assert task["status"] == "queued"
    assert task["forge"]["branch"].startswith("realize/")
    assert "skills/shopping_list/" in task["forge"]["sparse_paths"]
    assert "docs/requirements/shopping_list/" in task["forge"]["sparse_paths"]
    assert not any(path.startswith(".adaos/tasks/") for path in task["forge"]["sparse_paths"])

    registered = service.register_dev_node({"node_id": "devnode.test"})
    assert registered["registration"]["status"] == "registered_waiting"

    assignment_result = service.poll_assignment("devnode.test")
    assignment = assignment_result["assignment"]
    assert assignment_result["assigned"] is True
    assert assignment["schema"] == "adaos.skill_factory.dev_task_assignment.v1"
    assert assignment["forge"]["branch"] == task["forge"]["branch"]
    assert assignment["forge"]["branch_creator"] == "dev_node"

    completed = service.complete_task(
        _dev_result(
            task_id=task["task_id"],
            assignment=assignment,
            node_id="devnode.test",
            changed_paths=[
                "skills/shopping_list/skill.yaml",
            ],
        )
    )
    assert completed["task"]["status"] == "completed"
    assert completed["ready_event"]["schema"] == "adaos.skill_factory.dev_ready_event.v1"
    assert completed["ready_event"]["next_action"] == ["pull_revision", "validate_locally", "show_to_user"]
    assert completed["task"]["provenance"]["schema"] == "adaos.skill_factory.task_provenance.v1"


def test_queue_persists_request_by_ref_and_assigns_bounded_context(tmp_path: Path) -> None:
    permission_facet = {
        "schema": "adaos.builder.application_permissions.v1",
        "status": "present",
        "project_ref": "project:ref_only_context",
        "repair_required": True,
        "authoring_contract": {
            "schema": "adaos.builder.application_permission_authoring.v1",
            "project_manifest_contract": {"top_level_fields": ["permission_profile"]},
        },
    }
    service = SkillFactoryService(state_dir=tmp_path)
    full_packet = {
        "schema": "adaos.builder.context_packet.v1",
        "digest": "sha256:" + "a" * 64,
        "requirements": {"detail": "large-context-marker-" + "x" * 20_000},
        "facets": {"application_permissions": permission_facet},
    }
    projection = {
        "schema": "adaos.builder.context_projection.v1",
        "requirements": {"summary": "bounded-context-marker"},
        "facets": {
            "application_permissions": {
                "status": "present",
                "repair_required": True,
                "compiler_view": {
                    "digest": "sha256:" + "f" * 64,
                },
            }
        },
        "compiler_views": [
            {
                "facet": "application_permissions",
                "digest": "sha256:" + "f" * 64,
            }
        ],
    }
    development_context = {
        "schema": "adaos.builder.development_context_receipt.v1",
        "digest": "sha256:" + "c" * 64,
        "execution_budget": {"max_tokens": 10_000},
    }
    prototype_handoff = {
        "schema": "adaos.builder.prototype_handoff.v1",
        "digest": "sha256:" + "d" * 64,
        "prototype_id": "prototype.ref-only",
    }
    continuation_checkpoint = {
        "schema": "adaos.builder.automation_continuation_checkpoint.v1",
        "digest": "sha256:" + "e" * 64,
        "mode": "continue",
    }
    submitted = service.submit_realize_request(
        {
            "request_id": "realize.ref-only-context",
            "target": {"type": "skill", "id": "ref_only_context"},
            "artifacts": {
                "context_packet": full_packet,
                "context_packet_ref": "artifact:sha256:" + "b" * 64,
                "context_packet_digest": full_packet["digest"],
                "context_projection": projection,
                "development_context": development_context,
                "prototype_handoff": prototype_handoff,
                "continuation_checkpoint": continuation_checkpoint,
            },
        }
    )

    raw_state = json.loads(service.state_path.read_text(encoding="utf-8"))
    persisted = raw_state["tasks"][submitted["task"]["task_id"]]
    assert "realize_request" not in persisted
    assert persisted["realize_request_ref"].startswith("artifact://context/sha256/")
    assert "large-context-marker" not in service.state_path.read_text(encoding="utf-8")
    request_artifacts = service.read_task(submitted["task"]["task_id"])[
        "realize_request"
    ]["artifacts"]
    for field in (
        "context_packet",
        "development_context",
        "prototype_handoff",
        "continuation_checkpoint",
    ):
        assert field not in request_artifacts
        assert request_artifacts[f"{field}_ref"].startswith(
            "artifact://context/sha256/"
        )
        assert request_artifacts[f"{field}_artifact_digest"].startswith("sha256:")
    contexts = ContextControlService(state_dir=tmp_path)
    assert contexts.get_artifact(request_artifacts["context_packet_ref"]) == full_packet

    restarted = SkillFactoryService(state_dir=tmp_path)
    restarted.register_dev_node({"node_id": "devnode.ref-only"})
    assignment = restarted.poll_assignment("devnode.ref-only")["assignment"]
    assigned_artifacts = assignment["realize_request"]["artifacts"]
    assert "context_packet" not in assigned_artifacts
    assert assigned_artifacts["context_projection"] == projection
    assert assigned_artifacts["context_compiler_facets"] == {
        "application_permissions": permission_facet
    }
    assert assigned_artifacts["context_packet_ref"].startswith(
        "artifact://context/sha256/"
    )
    assert assigned_artifacts["development_context"] == development_context
    assert assigned_artifacts["prototype_handoff"] == prototype_handoff
    assert assigned_artifacts["continuation_checkpoint"] == continuation_checkpoint


def test_legacy_inline_task_migrates_on_write_and_cold_reads_restore_it(
    tmp_path: Path,
) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    submitted = service.submit_realize_request(
        {
            "request_id": "realize.legacy-inline",
            "target": {"type": "skill", "id": "legacy_inline"},
            "snapshot_context": {
                "schema": "adaos.skill_factory.task_context.v1",
                "provenance": [
                    {"kind": "legacy", "ref": "legacy-snapshot-" + "s" * 40_000}
                ],
            },
        }
    )
    task_id = submitted["task"]["task_id"]
    legacy_task = service.read_task(task_id)
    legacy_task["realize_request"]["legacy_payload"] = "request-" + "r" * 40_000
    provenance = {
        "schema": "adaos.skill_factory.task_provenance.v1",
        "runner_version": "legacy-runner",
        "snapshot_refs": ["provenance-" + "p" * 40_000],
    }
    legacy_result = {
        "schema": "adaos.skill_factory.dev_result.v1",
        "status": "completed",
        "notes": ["result-" + "z" * 40_000],
        "provenance": provenance,
    }
    legacy_task.update(
        {
            "result": legacy_result,
            "provenance": provenance,
        }
    )
    for key in (
        "realize_request_ref",
        "realize_request_digest",
        "snapshot_context_ref",
        "snapshot_context_digest",
        "result_ref",
        "result_digest",
        "provenance_ref",
        "provenance_digest",
    ):
        legacy_task.pop(key, None)
    raw_state = json.loads(service.state_path.read_text(encoding="utf-8"))
    raw_state["tasks"][task_id] = legacy_task
    service.state_path.write_text(
        json.dumps(raw_state, ensure_ascii=False),
        encoding="utf-8",
    )
    legacy_size = service.state_path.stat().st_size

    service.register_dev_node({"node_id": "devnode.legacy-migration"})

    migrated_state = json.loads(service.state_path.read_text(encoding="utf-8"))
    migrated_task = migrated_state["tasks"][task_id]
    assert service.state_path.stat().st_size < legacy_size // 4
    for field in (
        "realize_request",
        "snapshot_context",
        "result",
        "provenance",
    ):
        assert field not in migrated_task
    for field in (
        "realize_request_ref",
        "snapshot_context_ref",
        "result_ref",
        "provenance_ref",
    ):
        assert migrated_task[field].startswith("artifact://context/sha256/")

    restarted = SkillFactoryService(state_dir=tmp_path)
    restored = restarted.read_task(task_id)
    assert restored["realize_request"]["legacy_payload"].startswith("request-")
    assert restored["snapshot_context"]["provenance"][0]["ref"].startswith(
        "legacy-snapshot-"
    )
    assert restored["result"]["notes"] == legacy_result["notes"]
    assert restored["provenance"] == provenance
    assignment = restarted.poll_assignment(
        "devnode.legacy-migration",
        task_id=task_id,
    )["assignment"]
    assert assignment["snapshot_context"] == restored["snapshot_context"]
    assert assignment["realize_request"] == restored["realize_request"]


def test_realize_request_rejects_mismatched_canonical_artifact_binding(
    tmp_path: Path,
) -> None:
    service = SkillFactoryService(state_dir=tmp_path)

    with pytest.raises(ValueError, match="context_packet_ref does not match"):
        service.submit_realize_request(
            {
                "target": {"type": "skill", "id": "mismatched_context"},
                "artifacts": {
                    "context_packet": {
                        "schema": "adaos.builder.context_packet.v1",
                        "digest": "sha256:" + "a" * 64,
                    },
                    "context_packet_ref": (
                        "artifact://context/sha256/" + "b" * 64
                    ),
                },
            }
        )


def test_assignment_fails_closed_when_required_handoff_artifact_is_missing(
    tmp_path: Path,
) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    submitted = service.submit_realize_request(
        {
            "target": {"type": "skill", "id": "missing_handoff"},
            "artifacts": {
                "development_context": {
                    "schema": "adaos.builder.development_context_receipt.v1",
                    "digest": "sha256:" + "c" * 64,
                },
            },
        }
    )
    request = submitted["task"]["realize_request"]
    ref = request["artifacts"]["development_context_ref"]
    artifact_name = ref.rsplit("/", 1)[-1]
    (ContextControlService(state_dir=tmp_path).artifact_root / f"{artifact_name}.json").unlink()
    restarted = SkillFactoryService(state_dir=tmp_path)
    restarted.register_dev_node({"node_id": "devnode.missing-handoff"})

    with pytest.raises(RuntimeError, match="development_context artifact is unavailable"):
        restarted.poll_assignment("devnode.missing-handoff")


def test_targeted_poll_assigns_the_requested_task_not_an_older_queue_item(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    older = service.submit_realize_request(
        {
            "request_id": "realize.test.older",
            "target": {"type": "scenario", "id": "older"},
        }
    )["task"]
    requested = service.submit_realize_request(
        {
            "request_id": "realize.test.requested",
            "target": {"type": "scenario", "id": "requested"},
        }
    )["task"]
    service.register_dev_node({"node_id": "devnode.targeted"})

    assignment = service.poll_assignment(
        "devnode.targeted",
        task_id=requested["task_id"],
    )

    assert assignment["assigned"] is True
    assert assignment["assignment"]["task_id"] == requested["task_id"]
    tasks = {
        item["task_id"]: item
        for item in service.snapshot(include_tasks=True)["tasks"]
    }
    assert tasks[older["task_id"]]["status"] == "queued"
    assert tasks[requested["task_id"]]["status"] == "assigned"


def test_skill_factory_fails_closed_on_corrupt_authoritative_state(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    service.state_path.parent.mkdir(parents=True, exist_ok=True)
    service.state_path.write_text("", encoding="utf-8")

    with pytest.raises(RuntimeError, match="failed to read Skill Factory state"):
        service.snapshot(include_tasks=True)


def test_skill_factory_reads_do_not_mutate_or_wait_for_mutation_lock(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request(
        {"target": {"type": "skill", "id": "read_only_projection"}}
    )["task"]

    monkeypatch.setattr(
        SkillFactoryService,
        "_write_state",
        lambda *_args, **_kwargs: pytest.fail("read projection attempted a state write"),
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "_expire_overdue_tasks",
        lambda *_args, **_kwargs: pytest.fail("read projection attempted timeout mutation"),
    )

    # Holding the mutation fence in this thread would deadlock any read path
    # that tried to participate in the global write protocol on Windows.
    with service._state_lock():
        observed = service.read_task(task["task_id"])
        snapshot = service.snapshot(include_tasks=True)

    assert observed["task_id"] == task["task_id"]
    assert [item["task_id"] for item in snapshot["tasks"]] == [task["task_id"]]
    assert snapshot["diagnostics"]["projection_consistency"] == "atomic_document"


def test_atomic_state_read_retries_sharing_errors_but_not_corrupt_documents(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline import storage
    path = tmp_path / "state.json"
    calls = []
    def read(_self, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise PermissionError("replacement in progress")
        return '{"tasks": {"task.one": {"status": "running"}}}'
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(storage, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(storage.time, "sleep", lambda _delay: None)
    assert storage.read_atomic_json(path)["tasks"]["task.one"]["status"] == "running"
    assert len(calls) == 2
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: "broken JSON")
    with pytest.raises(json.JSONDecodeError):
        storage.read_atomic_json(path)
    def denied(*args, **kwargs):
        raise PermissionError("permanent failure")
    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(PermissionError):
        storage.read_atomic_json(path, attempts=2)


def test_skill_factory_rejects_result_outside_sparse_paths(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "scenario", "id": "morning"}})["task"]
    service.register_dev_node({"node_id": "devnode.test"})
    assignment = service.poll_assignment("devnode.test")["assignment"]

    try:
        service.complete_task(
            {
                "task_id": task["task_id"],
                "node_id": "devnode.test",
                "status": "completed",
                "commit_hash": "abc123",
                "branch": assignment["forge"]["branch"],
                "changed_paths": [
                    "skills/other/skill.yaml",
                    assignment["evidence"]["expected_paths"]["provenance"],
                ],
                "provenance": {"runner_version": "pytest-runner/1.0"},
            }
        )
    except ValueError as exc:
        assert "outside the task sparse checkout" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected result path validation failure")


def test_realize_request_adds_policy_and_snapshot_context(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)

    request = service.normalize_realize_request(
        {
            "target": {"type": "connector", "id": "github_sync"},
            "constraints": {"new_dependencies": ["httpx"], "no_external_api": False},
            "artifacts": {"requirement_spec_id": "req.github_sync.v1"},
            "mock_fixture_ids": ["fixture.github_sync.empty"],
        }
    )

    policy = request["realization_policy"]
    assert policy["schema"] == "adaos.skill_factory.realization_policy.v1"
    assert policy["classification"] == "manual_only"
    assert policy["manual_approval_required"] is True
    assert "manual_only:external_io" in policy["reasons"]
    assert "manual_only:new_dependencies" in policy["reasons"]

    context = request["snapshot_context"]
    assert context["schema"] == "adaos.skill_factory.task_context.v1"
    assert context["privacy"]["secrets_absent"] is True
    assert context["privacy"]["raw_user_data_absent"] is True
    assert context["mock_data"]["deterministic"] is True
    assert context["mock_data"]["fixture_ids"] == ["fixture.github_sync.empty"]
    assert context["provenance"] == [{"kind": "requirement_spec_id", "ref": "req.github_sync.v1"}]

    blocked = service.normalize_realize_request(
        {
            "target": {"type": "skill", "id": "secret_reader"},
            "constraints": {"read_secrets": True},
        }
    )
    assert blocked["realization_policy"]["classification"] == "disallowed"
    assert blocked["realization_policy"]["disallowed"] is True


def test_skill_factory_result_records_dependency_delta(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "dep_demo"}})["task"]
    service.register_dev_node({"node_id": "devnode.test"})
    assignment = service.poll_assignment("devnode.test")["assignment"]

    completed = service.complete_task(
        _dev_result(
            task_id=task["task_id"],
            assignment=assignment,
            node_id="devnode.test",
            changed_paths=[
                "skills/dep_demo/skill.yaml",
                "skills/dep_demo/pyproject.toml",
            ],
            dependency_changes=[{"name": "httpx", "action": "add"}],
        )
    )

    delta = completed["task"]["dependency_delta"]
    assert delta["changed"] is True
    assert delta["review_required"] is True
    assert "skills/dep_demo/pyproject.toml" in delta["files"]
    assert completed["task"]["provenance"]["dependency_changes"] == [{"name": "httpx", "action": "add"}]


def test_skill_factory_idempotent_completion_survives_restart(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "restart_demo"}})["task"]
    service.register_dev_node({"node_id": "devnode.test"})
    assignment = service.poll_assignment("devnode.test")["assignment"]
    result = _dev_result(
        task_id=task["task_id"],
        assignment=assignment,
        node_id="devnode.test",
        changed_paths=["skills/restart_demo/skill.yaml"],
    )
    result["notes"] = ["large-result-marker-" + "z" * 20_000]

    completed = service.complete_task(result)
    duplicate = service.complete_task(result)
    restarted = SkillFactoryService(state_dir=tmp_path).snapshot(include_tasks=True)
    raw_state_text = service.state_path.read_text(encoding="utf-8")
    raw_state = json.loads(raw_state_text)
    raw_task = raw_state["tasks"][task["task_id"]]

    assert completed["task"]["status"] == "completed"
    assert completed["task"]["result"]["notes"] == result["notes"]
    assert completed["task"]["provenance"]["schema"] == (
        "adaos.skill_factory.task_provenance.v1"
    )
    assert duplicate["duplicate"] is True
    assert duplicate["ready_event"]["event_id"] == completed["ready_event"]["event_id"]
    assert "result" not in raw_task
    assert "provenance" not in raw_task
    assert raw_task["result_ref"].startswith("artifact://context/sha256/")
    assert raw_task["provenance_ref"].startswith("artifact://context/sha256/")
    assert "large-result-marker" not in raw_state_text
    persisted = {item["task_id"]: item for item in restarted["tasks"]}
    assert persisted[task["task_id"]]["status"] == "completed"
    assert persisted[task["task_id"]]["result"]["notes"] == result["notes"]
    assert persisted[task["task_id"]]["provenance"]["runner_version"] == (
        "pytest-runner/1.0"
    )
    assert restarted["ready_events"][0]["task_id"] == task["task_id"]


def test_skill_factory_cancel_is_terminal_for_late_worker_updates(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "cancel_demo"}})["task"]
    service.register_dev_node({"node_id": "devnode.test"})
    assignment = service.poll_assignment("devnode.test")["assignment"]
    service.report_progress(
        task["task_id"],
        {"node_id": "devnode.test", "status": "in_progress", "message": "working"},
    )

    cancelled = service.cancel_task(task["task_id"], reason="user cancelled", actor="test")

    assert cancelled["task"]["status"] == "cancelled"
    with pytest.raises(ValueError, match="is terminal: cancelled"):
        service.report_progress(
            task["task_id"],
            {"node_id": "devnode.test", "status": "tests_running", "message": "late update"},
        )
    with pytest.raises(ValueError, match="is terminal: cancelled"):
        service.complete_task(
            _dev_result(
                task_id=task["task_id"],
                assignment=assignment,
                node_id="devnode.test",
                changed_paths=["skills/cancel_demo/skill.yaml"],
            )
        )
    persisted = {item["task_id"]: item for item in service.snapshot(include_tasks=True)["tasks"]}
    assert persisted[task["task_id"]]["status"] == "cancelled"
    with pytest.raises(ValueError, match="is terminal: cancelled"):
        service.fail_task({"task_id": task["task_id"], "node_id": "devnode.test",
                           "message": "late failure", "retry_requested": True})
    assert service.read_task(task["task_id"])["status"] == "cancelled"


def test_task_stages_follow_persisted_receipts_and_separate_attempts():
    from adaos.services.skill_factory import task_execution_stages
    from adaos.services.builder.automation import BuilderAutomationService

    start = "2026-12-01T10:00:00+00:00"
    task = {"task_id": "task.example", "status": "in_progress", "attempts": 2, "assigned_at": start,
            "progress": [{"stage": "model_execution", "attempt": 1, "at": start},
                         {"stage": "in_progress", "at": start},
                         {"stage": "context_preparation", "attempt": 2, "at": start},
                         {"stage": "deterministic_validation", "attempt": 2, "at": "2026-12-01T10:00:02+00:00"}]}
    rows = task_execution_stages(task)
    assert [row["stage"] for row in rows] == ["assigned", "context_preparation", "deterministic_validation"]
    assert rows[1]["elapsed_ms"] == 2000 and "ended_at" not in rows[-1]
    task.update(status="cancelled", cancelled_at="2026-12-01T10:00:05+00:00")
    summary = BuilderAutomationService.compact_session({"current_task_id": task["task_id"], "task": task})
    assert summary["execution_stages"][-1]["elapsed_ms"] == 3000
    assert not BuilderAutomationService.compact_session({"current_task_id": "other", "task": task})["execution_stages"]


def test_task_query_reuses_only_unchanged_atomic_state_and_returns_detached_values(tmp_path, monkeypatch):
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "query_cache"}})["task"]
    original = SkillFactoryService._read_state
    reads = []
    monkeypatch.setattr(SkillFactoryService, "_read_state", lambda self: reads.append(True) or original(self))
    first = service.read_task(task["task_id"])
    first["status"] = "caller mutation"
    for _ in range(10):
        assert service.read_task(task["task_id"])["status"] == "queued"
    with monkeypatch.context() as scoped:
        scoped.setattr(SkillFactoryService, "_compat_task", lambda *_: pytest.fail("hydrated task during status check"))
        assert service.read_task_status(task["task_id"]) == "queued"
    assert len(reads) == 1
    service.cancel_task(task["task_id"], actor="operator")
    assert service.read_task(task["task_id"])["status"] == "cancelled"
    assert len(reads) == 3  # mutation reads fresh, then query observes replacement


@pytest.mark.parametrize("late_cancel_error", [True, False])
def test_skill_factory_reconciles_only_proven_legacy_cancel_race(tmp_path: Path, late_cancel_error: bool) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "cancel_race"}})["task"]
    service.register_dev_node({"node_id": "devnode.test"})
    service.poll_assignment("devnode.test")
    cancelled = service.cancel_task(task["task_id"], reason="operator guard", actor="operator")["task"]
    # Reproduce the historical on-disk state left by the pre-fix late writer.
    state = service._read_state()
    stored = state["tasks"][task["task_id"]]
    stored["status"] = "failed"
    stored["failure_history"] = [{"message": "task is terminal: cancelled" if late_cancel_error else "another failure",
                                  "reported_at": cancelled["cancelled_at"]}]
    service._write_state(state)
    result = service.cancel_task(task["task_id"], actor="operator")
    assert result["ok"] is late_cancel_error
    assert result["task"]["status"] == ("cancelled" if late_cancel_error else "failed")
    assert result["task"]["cancelled_at"] == cancelled["cancelled_at"]


def test_skill_factory_cannot_cancel_completed_or_committing_task(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "terminal_demo"}})["task"]
    service.register_dev_node({"node_id": "devnode.test"})
    assignment = service.poll_assignment("devnode.test")["assignment"]
    service.report_progress(
        task["task_id"],
        {"node_id": "devnode.test", "status": "commit_ready", "message": "committing"},
    )

    committing = service.cancel_task(task["task_id"])
    assert committing["ok"] is False
    assert committing["terminal"] is False
    assert committing["task"]["status"] == "commit_ready"

    service.complete_task(
        _dev_result(
            task_id=task["task_id"],
            assignment=assignment,
            node_id="devnode.test",
            changed_paths=["skills/terminal_demo/skill.yaml"],
        )
    )
    completed = service.cancel_task(task["task_id"])
    assert completed["ok"] is False
    assert completed["terminal"] is True
    assert completed["task"]["status"] == "completed"


def test_skill_factory_recovers_validated_result_without_requeue(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "recover_demo"}})["task"]
    service.register_dev_node({"node_id": "devnode.test"})
    assignment = service.poll_assignment("devnode.test")["assignment"]
    service.fail_task(
        {
            "task_id": task["task_id"],
            "node_id": "devnode.test",
            "message": "post-commit activation failed",
            "retryable": True,
        }
    )
    result = _dev_result(
        task_id=task["task_id"],
        assignment=assignment,
        node_id="devnode.test",
        changed_paths=["skills/recover_demo/skill.yaml"],
    )

    recovered = service.recover_task_result(
        {
            **result,
            "recovery": {
                "reason": "activate preserved validated result",
                "validated_run_ref": f"skill-factory-run:{task['task_id']}",
                "actor": "test",
            },
        }
    )

    assert recovered["recovered"] is True
    assert recovered["task"]["status"] == "completed"
    assert recovered["task"]["attempts"] == 1
    assert recovered["task"]["result_recovery_history"][-1]["failure_id"]
    assert recovered["task"]["result_recovery_history"][-1]["validated_run_ref"] == f"skill-factory-run:{task['task_id']}"
    assert len(recovered["task"]["failure_history"]) == 1


def test_skill_factory_operator_controls_pause_drain_quarantine_and_retry(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request({"target": {"type": "skill", "id": "ops_demo"}})["task"]

    service.register_dev_node({"node_id": "devnode.pause"})
    paused = service.set_queue_paused(paused=True, reason="maintenance", actor="operator")
    assert paused["queue"]["paused"] is True
    assert service.poll_assignment("devnode.pause")["reason"] == "queue_paused"

    service.set_queue_paused(paused=False, actor="operator")
    service.drain_dev_node("devnode.pause", reason="retire", actor="operator")
    assert service.poll_assignment("devnode.pause")["reason"] == "node_draining"

    service.register_dev_node({"node_id": "devnode.quarantine"})
    service.quarantine_dev_node("devnode.quarantine", reason="bad image", actor="operator")
    assert service.poll_assignment("devnode.quarantine")["reason"] == "node_quarantined"

    service.register_dev_node({"node_id": "devnode.revoke"})
    revoked = service.revoke_dev_node_credentials("devnode.revoke", reason="lost token", actor="operator")
    assert revoked["node"]["credentials_revoked"] is True
    assert service.poll_assignment("devnode.revoke")["reason"] == "credentials_revoked"
    try:
        service.report_progress(task["task_id"], {"node_id": "devnode.revoke", "status": "in_progress"})
    except ValueError as exc:
        assert "credentials are revoked" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected revoked node report rejection")

    service.register_dev_node({"node_id": "devnode.worker"})
    assignment = service.poll_assignment("devnode.worker")["assignment"]
    service.fail_task(
        {
            "task_id": task["task_id"],
            "node_id": "devnode.worker",
            "message": "test failure",
            "retryable": True,
        }
    )

    retried = service.retry_task(task["task_id"], reason="operator retry", actor="operator")
    assert retried["task"]["status"] == "queued"
    assert "devnode.worker" in retried["task"]["avoid_node_ids"]
    assert service.poll_assignment("devnode.worker")["reason"] == "queue_empty"

    service.register_dev_node({"node_id": "devnode.worker2"})
    reassigned = service.poll_assignment("devnode.worker2")
    assert reassigned["assigned"] is True
    assert reassigned["assignment"]["task_id"] == assignment["task_id"]


def test_builder_realize_request_preserves_local_fallback(tmp_path: Path) -> None:
    service = _builder_service(tmp_path)
    draft_result = service.create_draft(
        kind="skill",
        artifact_id="demo_realize",
        source_idea="Create a demo skill that can be realized remotely.",
        webspace_id="builder-test",
    )

    result = service.create_realize_request(
        draft_id=draft_result["draft"]["draft_id"],
        user_subnet_id="subnet-test",
        submit_remote=False,
        create_pending_action=False,
    )

    request = result["realize_request"]
    assert result["mode"] == "local_fallback"
    assert result["remote_submitted"] is False
    assert request["schema"] == REALIZE_REQUEST_SCHEMA
    assert request["target"] == {"type": "skill", "id": "demo_realize"}
    assert "skills/demo_realize/" in request["repo"]["sparse_paths"]
    assert Path(result["request_dir"], "realize_request.json").exists()


def test_builder_realize_never_submits_remote_before_admitted_decision(tmp_path: Path) -> None:
    service = _builder_service(tmp_path)
    draft_result = service.create_draft(
        kind="skill",
        artifact_id="demo_guarded_realize",
        source_idea="Create a guarded remote realization.",
        webspace_id="builder-test",
    )

    result = service.create_realize_request(
        draft_id=draft_result["draft"]["draft_id"],
        user_subnet_id="subnet-test",
        submit_remote=True,
        create_pending_action=True,
    )

    assert result["ok"] is False
    assert result["mode"] == "approval_unavailable"
    assert result["remote_submitted"] is False
    assert result["remote"] is None
    assert "pending_action_choice_closure_missing" in result["pending_action_error"]


def test_skill_factory_projects_root_mcp_profile_without_secret(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request(
        {
            "target": {"type": "skill", "id": "mcp_enabled_skill"},
            "mcp": {
                "root_mcp": {
                    "url": "https://ru.api.inimatic.com/v1/root/mcp",
                    "server_name": "adaos-root",
                    "bearer_token_env_var": "ADAOS_ROOT_MCP_AUTH",
                    "access_token": "must-not-persist",
                    "enabled_tools": ["get_status", "get_builder_context"],
                    "target_id": "hub:sn_demo",
                }
            },
        }
    )["task"]

    persisted_root_mcp = task["mcp"]["root_mcp"]
    assert persisted_root_mcp["server_name"] == "adaos_root"
    assert persisted_root_mcp["url"] == "https://ru.api.inimatic.com/v1/root/mcp"
    assert persisted_root_mcp["bearer_token_env_var"] == "ADAOS_ROOT_MCP_AUTH"
    assert persisted_root_mcp["bound_target_id"] == "hub:sn_demo"
    assert "access_token" not in persisted_root_mcp

    service.register_dev_node({"node_id": "devnode.mcp"})
    assignment = service.poll_assignment("devnode.mcp")["assignment"]
    assigned_root_mcp = assignment["mcp"]["root_mcp"]
    assert assigned_root_mcp == persisted_root_mcp
    assert assignment["mcp"]["access_token"].startswith("sf_task_")


def test_skill_factory_validates_task_bearer_and_rejects_cross_task_use(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    first = service.submit_realize_request(
        {
            "target": {"type": "skill", "id": "lease_first"},
            "user_subnet_id": "sn_lease",
            "source": {"type": "dev_ticket", "text": "Show token usage and remaining quota"},
        }
    )["task"]
    second = service.submit_realize_request(
        {"target": {"type": "skill", "id": "lease_second"}}
    )["task"]
    service.register_dev_node({"node_id": "devnode.lease"})
    assignment = service.poll_assignment("devnode.lease", task_id=first["task_id"])["assignment"]
    access_token = assignment["mcp"]["access_token"]

    validated = service.validate_task_access_token(
        access_token,
        task_id=first["task_id"],
        node_id="devnode.lease",
    )

    assert validated["task_id"] == first["task_id"]
    assert validated["node_id"] == "devnode.lease"
    assert "read_capability_snapshot" in validated["scopes"]
    assert validated["subnet_id"] == "sn_lease"
    assert validated["allowed_target_ids"] == ["hub:sn_lease"]
    assert validated["context_query"] == (
        "Show token usage and remaining quota lease_first"
    )
    assert assignment["subnet_id"] == "sn_lease"
    assert assignment["mcp"]["bound_target_id"] == "hub:sn_lease"
    with pytest.raises(ValueError, match="another task"):
        service.validate_task_access_token(access_token, task_id=second["task_id"])
    with pytest.raises(ValueError, match="does not allow scope"):
        service.validate_task_access_lease(
            access_token,
            task_id=first["task_id"],
            node_id="devnode.lease",
            scope="write_production",
        )


def test_skill_factory_throttles_access_usage_state_rewrites(monkeypatch, tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    task = service.submit_realize_request(
        {"target": {"type": "skill", "id": "lease_throttle"}}
    )["task"]
    service.register_dev_node({"node_id": "devnode.throttle"})
    assignment = service.poll_assignment("devnode.throttle", task_id=task["task_id"])["assignment"]
    token = assignment["mcp"]["access_token"]
    original_write = SkillFactoryService._write_state
    write_count = 0

    def counted_write(self, state):
        nonlocal write_count
        write_count += 1
        return original_write(self, state)

    monkeypatch.setattr(SkillFactoryService, "_write_state", counted_write)

    for _ in range(3):
        validated = service.validate_task_access_token(token, task_id=task["task_id"])
        assert validated["task_id"] == task["task_id"]

    assert write_count == 1


def test_skill_factory_compacts_terminal_tasks_with_reviewed_digest(tmp_path: Path) -> None:
    service = SkillFactoryService(state_dir=tmp_path)
    state = service._initial_state()
    for index in range(5):
        task_id = f"task.archive.{index}"
        state["tasks"][task_id] = {
            "task_id": task_id,
            "status": "completed",
            "created_at": f"2026-01-0{index + 1}T00:00:00+00:00",
            "updated_at": f"2026-01-0{index + 1}T01:00:00+00:00",
            "target": {"type": "skill", "id": f"archive_{index}"},
            "access_lease": {"status": "revoked"},
        }
        state["ready_events"].append({"task_id": task_id, "status": "completed"})
    service._write_state(state)

    plan = service.compact_state(
        apply=False,
        keep_terminal=2,
        min_age_seconds=0,
    )
    assert plan["candidate_count"] == 3
    with pytest.raises(ValueError, match="digest"):
        service.compact_state(
            apply=True,
            reviewed_plan_digest="wrong",
            keep_terminal=2,
            min_age_seconds=0,
        )

    result = service.compact_state(
        apply=True,
        reviewed_plan_digest=plan["plan_digest"],
        keep_terminal=2,
        min_age_seconds=0,
    )

    assert result["archived_count"] == 3
    assert result["remaining_task_count"] == 2
    assert result["remaining_ready_event_count"] == 2
    archived_id = result["archived_task_ids"][0]
    assert service.read_task(archived_id)["task_id"] == archived_id
    archive_index = json.loads(service.archive_index_path.read_text(encoding="utf-8"))
    assert set(archive_index["tasks"]) == set(result["archived_task_ids"])


def test_task_mcp_context_query_extracts_brief_without_evidence_noise() -> None:
    query = _task_mcp_context_query(
        {
            "target": {"type": "skill", "id": "usage_skill"},
            "source": {
                "text": json.dumps(
                    {
                        "summary": "Show token usage and remaining quota",
                        "component_ref": "modal:usage",
                        "input_evidence_refs": [
                            {"path": "trace/" + "x" * 3000}
                        ],
                    }
                )
            },
            "acceptance": {"checks": ["Render authoritative quota data"]},
        }
    )

    assert query == (
        "Show token usage and remaining quota modal:usage usage_skill "
        "Render authoritative quota data"
    )
    assert "trace/" not in query


def test_root_mcp_exposes_skill_factory_plane_and_status(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))

    from adaos.services.root_mcp.service import invoke_tool, list_tool_contracts

    contracts = list_tool_contracts(plane_id="skill_factory_task")
    contract_ids = {item.id for item in contracts}
    assert "skill_factory.get_status" in contract_ids
    assert "skill_factory.submit_realize_request" in contract_ids
    assert "skill_factory.poll_assignment" in contract_ids
    assert "skill_factory.set_queue_paused" in contract_ids
    assert "skill_factory.drain_dev_node" in contract_ids
    assert "skill_factory.quarantine_dev_node" in contract_ids
    assert "skill_factory.revoke_dev_node_credentials" in contract_ids
    assert "skill_factory.retry_task" in contract_ids

    response = invoke_tool(
        "skill_factory.get_status",
        arguments={"include_tasks": False},
        actor="test",
        auth_method="owner_token",
        auth_context={"capabilities": ["*"]},
    )
    assert response.ok is True
    assert response.result["skill_factory"]["queue"]["queued"] == 0
