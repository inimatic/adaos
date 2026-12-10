from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.applications.dev_data_lifecycle import (
    LocalDevSkillDataLifecycle,
)
from adaos.services.applications.native_data_adoption import (
    is_adopted_native_data,
)
from adaos.services.applications.runtime_channel import RuntimeChannelConflict
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment


def _target_manifest() -> dict:
    return {
        "name": "builder_sdk_control_skill",
        "version": "0.2.13",
        "memory_budget": {
            "caches": [{"name": "sessions", "storage": "skill_memory"}]
        },
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
            "coordination_files": [],
            "legacy_adoption": "core_managed_only",
        },
    }


def _legacy_runtime(tmp_path: Path) -> tuple[Path, SkillRuntimeEnvironment, dict]:
    skills_root = tmp_path / "dev" / "sn_test" / "skills"
    skills_root.mkdir(parents=True)
    env = SkillRuntimeEnvironment(
        skills_root=skills_root,
        skill_name="builder_sdk_control_skill",
    )
    env.prepare_version("0.1.120")
    source_manifest = {
        "name": "builder_sdk_control_skill",
        "version": "0.1.120",
        "memory_budget": {},
    }
    slot = env.read_active_slot("0.1.120")
    resolved = env.build_slot_paths("0.1.120", slot).resolved_manifest
    resolved.parent.mkdir(parents=True, exist_ok=True)
    resolved.write_text(json.dumps(source_manifest), encoding="utf-8")
    memory = env.skill_memory_store_path("0.1.120")
    memory.parent.mkdir(parents=True, exist_ok=True)
    memory.write_text(
        json.dumps({"builder_skill.sessions": {"session.1": {"state": "automation"}}}),
        encoding="utf-8",
    )
    return skills_root, env, source_manifest


def test_dev_bucket_transition_adopts_core_memory_before_prepare_and_activation(
    tmp_path: Path,
) -> None:
    skills_root, env, _source_manifest = _legacy_runtime(tmp_path)
    target = _target_manifest()
    lifecycle = LocalDevSkillDataLifecycle(
        private_root=tmp_path,
        skills_root=skills_root,
        skill_id="builder_sdk_control_skill",
        target_version="0.2.13",
        target_manifest=target,
        request_id="task.01",
    )
    observed: list[str] = []

    def prepare():
        env.ensure_data_dirs("0.2.13")
        assert is_adopted_native_data(env.data_root("0.2.13"), target)
        observed.append("prepare")
        return SimpleNamespace(
            version="0.2.13",
            slot="B",
            resolved_manifest=tmp_path / "resolved.json",
        )

    prepared, evidence = lifecycle.prepare(prepare)
    assert observed == ["prepare"]
    assert evidence.mode == "fenced_native_dev_transition"
    assert json.loads(
        env.skill_memory_store_path("0.2.13").read_text(encoding="utf-8")
    ) == json.loads(
        env.skill_memory_store_path("0.1.120").read_text(encoding="utf-8")
    )

    completed = lifecycle.complete(
        prepared=prepared,
        active_slot="B",
        runtime_status={"ready": True, "active": True, "version": "0.2.13"},
    )
    assert completed["operation_id"] == evidence.operation_id
    assert completed["target_version"] == "0.2.13"


def test_dev_bucket_transition_reuses_exact_retained_transfer(tmp_path: Path) -> None:
    skills_root, env, _source_manifest = _legacy_runtime(tmp_path)
    target = _target_manifest()

    def run_once():
        lifecycle = LocalDevSkillDataLifecycle(
            private_root=tmp_path,
            skills_root=skills_root,
            skill_id="builder_sdk_control_skill",
            target_version="0.2.13",
            target_manifest=target,
            request_id="task.01",
        )

        def prepare():
            env.ensure_data_dirs("0.2.13")
            assert is_adopted_native_data(env.data_root("0.2.13"), target)
            return SimpleNamespace(
                version="0.2.13",
                slot="B",
                resolved_manifest=tmp_path / "resolved.json",
            )

        return lifecycle.prepare(prepare)

    _first_prepared, first = run_once()
    _second_prepared, second = run_once()
    assert second.operation_id == first.operation_id
    assert second.transfer_receipt == first.transfer_receipt


def test_dev_bucket_transition_rejects_unowned_legacy_state(tmp_path: Path) -> None:
    skills_root, env, _source_manifest = _legacy_runtime(tmp_path)
    foreign = env.data_root("0.1.120") / "db" / "foreign.sqlite"
    foreign.write_bytes(b"not-owned")

    with pytest.raises(ValueError):
        LocalDevSkillDataLifecycle(
            private_root=tmp_path,
            skills_root=skills_root,
            skill_id="builder_sdk_control_skill",
            target_version="0.2.13",
            target_manifest=_target_manifest(),
            request_id="task.01",
        )


def test_dev_bucket_transition_detects_test_mutation_before_activation(
    tmp_path: Path,
) -> None:
    skills_root, env, _source_manifest = _legacy_runtime(tmp_path)
    target = _target_manifest()
    lifecycle = LocalDevSkillDataLifecycle(
        private_root=tmp_path,
        skills_root=skills_root,
        skill_id="builder_sdk_control_skill",
        target_version="0.2.13",
        target_manifest=target,
        request_id="task.01",
    )

    def mutating_prepare():
        env.ensure_data_dirs("0.2.13")
        env.skill_memory_store_path("0.2.13").write_text(
            '{"unexpected":"test mutation"}', encoding="utf-8"
        )
        return SimpleNamespace(
            version="0.2.13",
            slot="B",
            resolved_manifest=tmp_path / "resolved.json",
        )

    with pytest.raises(
        RuntimeChannelConflict,
        match="skill memory changed",
    ):
        lifecycle.prepare(mutating_prepare)


def _empty_legacy_native_transition(tmp_path: Path):
    skills = tmp_path / "dev" / "sn_test" / "skills"
    skills.mkdir(parents=True)
    env = SkillRuntimeEnvironment(skills_root=skills, skill_name="recipes_skill")
    env.prepare_version("1.0.2")
    manifest_path = env.build_slot_paths("1.0.2", env.read_active_slot("1.0.2")).resolved_manifest
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps({"name": "recipes_skill", "version": "1.0.2"}), encoding="utf-8")
    source = env.data_root("1.0.2")
    log = source / "logs" / "tests.dev.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("retained Core DEV qualification", encoding="utf-8")
    target = {
        "name": "recipes_skill", "version": "1.1.0",
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1", "execution": "native_tools",
            "databases": [{"path": "planner.sqlite3", "migrations": [{
                "version": 1, "name": "planning_state",
                "statements": ["CREATE TABLE IF NOT EXISTS planning_state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)"],
            }]}],
            "state_files": [{"path": "recipes.json", "format": "json", "max_bytes": 16777216}],
        },
    }
    def admission():
        return LocalDevSkillDataLifecycle(private_root=tmp_path, skills_root=skills,
            skill_id="recipes_skill", target_version="1.1.0", target_manifest=target, request_id="task.empty-dev")
    return env, source, log, target, admission


def test_empty_legacy_dev_source_can_introduce_native_database_without_adopting_test_log(tmp_path):
    env, source, log, target, admission = _empty_legacy_native_transition(tmp_path)
    lifecycle = admission()
    assert lifecycle.legacy_empty_source
    assert lifecycle.contract_payload["legacy_empty_source"] is True
    def prepare():
        assert is_adopted_native_data(env.data_root("1.1.0"), target)
        with sqlite3.connect(env.data_root("1.1.0") / "planner.sqlite3") as db:
            assert db.execute("SELECT COUNT(*) FROM planning_state").fetchone()[0] == 0
            assert db.execute("SELECT version FROM adaos_schema_migrations").fetchone()[0] == 1
        return SimpleNamespace(version="1.1.0", slot="B", resolved_manifest=tmp_path / "resolved.json")
    prepared, evidence = lifecycle.prepare(prepare)
    assert evidence.transfer_receipt["legacy_empty_source"] is True
    assert evidence.transfer_receipt["state_files"]["recipes.json"] == {"present": False}
    assert log.read_text(encoding="utf-8") == "retained Core DEV qualification"
    assert not (source / "planner.sqlite3").exists()
    assert not (env.data_root("1.1.0") / "logs" / "tests.dev.log").exists()
    lifecycle.complete(prepared=prepared, active_slot="B",
                       runtime_status={"ready": True, "active": True, "version": "1.1.0"})


@pytest.mark.parametrize("path", ["recipes.json", "planner.sqlite3", "files/unknown"])
def test_empty_legacy_dev_source_refuses_any_application_owned_data_even_if_target_declares_it(tmp_path, path):
    _env, source, _log, _target, admission = _empty_legacy_native_transition(tmp_path)
    file = source / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b"must be preserved by an explicit adoption contract")
    with pytest.raises(ValueError, match="Undeclared runtime data"):
        admission()
    assert file.read_bytes() == b"must be preserved by an explicit adoption contract"


def test_empty_source_admission_is_rechecked_before_transfer(tmp_path):
    env, source, _log, _target, admission = _empty_legacy_native_transition(tmp_path)
    lifecycle = admission()
    (source / "recipes.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Undeclared runtime data"):
        lifecycle.prepare(lambda: pytest.fail("new legacy data requires its own adoption contract"))
    assert not (env.data_root("1.1.0") / "planner.sqlite3").exists()
