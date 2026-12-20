from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

import adaos.sdk.data.skill_env as skill_env_module
from adaos.sdk.data.skill_memory import (
    async_get as skill_memory_async_get,
    async_set as skill_memory_async_set,
    get as skill_memory_get,
    set as skill_memory_set,
)
from adaos.sdk.skill_env import (
    get_env,
    read_env,
    set_env,
    skill_data_root,
    skill_data_root_path,
    skill_env_path,
)
from adaos.domain.artifact_release import ArtifactSourceRef
from adaos.services.agent_context import get_ctx
from adaos.services.artifact_pipeline.packages import build_artifact_package
from adaos.services.skill import manager as skill_manager_module
from adaos.services.skill.declarations import runtime_stream_receiver_patterns
from adaos.services.skill.manager import SkillManager
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
from adaos.services.policy.lifecycle import current_lifecycle_authority


def test_dev_runtime_preparation_identity_uses_core_compatibility_version(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        skill_manager_module,
        "BUILD_INFO",
        SimpleNamespace(version="2.7.0.dev1", git_commit="commit-a"),
    )

    dev = skill_manager_module._runtime_preparation_identity(dev=True)
    workspace = skill_manager_module._runtime_preparation_identity()

    assert dev["core_identity"] == "2.7.0.dev1"
    assert workspace["core_identity"] == "commit-a"


class _Caps:
    def require(self, *_args, **_kwargs) -> None:
        return None


def test_failed_candidate_test_log_survives_slot_cleanup(tmp_path: Path) -> None:
    env = SkillRuntimeEnvironment(skills_root=tmp_path / "skills", skill_name="demo_skill")
    env.prepare_version("1.2.3")
    log_path = env.build_slot_paths("1.2.3", "B").logs_dir / "tests.log"
    log_path.write_text("collection failed\n", encoding="utf-8")

    archived = skill_manager_module._archive_failed_candidate_test_log(
        env=env,
        version="1.2.3",
        slot="B",
        log_path=log_path,
    )
    env.cleanup_slot("1.2.3", "B")

    assert archived is not None
    assert archived.read_text(encoding="utf-8") == "collection failed\n"


def test_tool_timeout_parser_accepts_timeout_seconds_and_legacy_timeout() -> None:
    assert SkillManager._tool_timeout_seconds({"timeout_seconds": 120}, 30.0) == 120.0
    assert SkillManager._tool_timeout_seconds({"timeout": 90}, 30.0) == 90.0
    assert SkillManager._tool_timeout_seconds({}, 30.0) == 30.0


def test_lifecycle_hook_binds_only_the_declared_tool_permissions(monkeypatch, tmp_path: Path) -> None:
    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    slot = SimpleNamespace(skill_name="media_library_agent")
    observed = []

    def run_slot_tool(**kwargs):
        observed.append((kwargs["tool_name"], current_lifecycle_authority()))
        return {"ready": True}

    monkeypatch.setattr(mgr, "_run_slot_tool", run_slot_tool)
    result = mgr._invoke_slot_lifecycle_hook(
        env=SimpleNamespace(),
        slot=slot,
        resolved_manifest={
            "lifecycle": {"rehydrate": "rehydrate"},
            "tools": {
                "rehydrate": {
                    "permissions": ["workspace.write", "providers.media.read"],
                },
                "unrelated": {"permissions": ["workspace.admin"]},
            },
        },
        hook_key="rehydrate",
        payload={"state": "active"},
    )

    assert result["result"] == {"ready": True}
    assert observed[0][0] == "rehydrate"
    authority = observed[0][1]
    assert authority is not None
    assert authority.skill_name == "media_library_agent"
    assert authority.hook_key == "rehydrate"
    assert authority.tool_name == "rehydrate"
    assert authority.permissions == ("providers.media.read", "workspace.write")
    assert current_lifecycle_authority() is None


def test_activate_for_space_can_defer_activation_event_until_handlers_reload(monkeypatch) -> None:
    emitted: list[tuple[str, dict, str]] = []
    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps(), bus=object())
    monkeypatch.setattr(mgr, "activate_runtime", lambda *_args, **_kwargs: "B")
    monkeypatch.setattr(
        skill_manager_module,
        "emit",
        lambda _bus, event_type, payload, source: emitted.append((event_type, payload, source)),
    )

    slot = mgr.activate_for_space(
        "demo_skill",
        version="1.2.3",
        slot="B",
        webspace_id="desktop",
        emit_activation=False,
    )

    assert slot == "B"
    assert emitted == []


@pytest.mark.parametrize(
    ("emit_activation", "expected_policy"),
    [(True, "project_inbox"), (False, "diagnostic_only")],
)
def test_activate_for_space_emits_policy_scoped_failure_observation(
    monkeypatch,
    emit_activation: bool,
    expected_policy: str,
) -> None:
    observations: list[dict] = []
    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps(), bus=object())
    monkeypatch.setattr(
        mgr,
        "activate_runtime",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("slot rejected")),
    )
    monkeypatch.setattr(
        skill_manager_module,
        "emit_runtime_activation_failure",
        lambda _bus, **kwargs: observations.append(dict(kwargs)),
    )

    with pytest.raises(RuntimeError, match="slot rejected"):
        mgr.activate_for_space(
            "demo_skill",
            version="1.2.3",
            slot="B",
            webspace_id="desktop",
            emit_activation=emit_activation,
        )

    assert observations[0]["component_id"] == "demo_skill"
    assert observations[0]["stage"] == "activation"
    assert observations[0]["report_policy"] == expected_policy


def test_stage_skill_sources_tolerates_empty_directory_residue(monkeypatch, tmp_path: Path) -> None:
    source = tmp_path / "source" / "residue_skill"
    (source / "handlers").mkdir(parents=True)
    (source / "handlers" / "main.py").write_text("def check():\n    return True\n", encoding="utf-8")
    (source / "skill.yaml").write_text("name: residue_skill\nversion: 1.0.0\n", encoding="utf-8")
    slot = SimpleNamespace(src_dir=tmp_path / "runtime" / "slots" / "B" / "src")
    (slot.src_dir / "skills" / "residue_skill").mkdir(parents=True)
    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    monkeypatch.setattr(mgr, "_remove_tree", lambda _path: None)

    staged = mgr._stage_skill_sources(source, slot)

    assert staged == slot.src_dir / "skills" / "residue_skill"
    assert (staged / "skill.yaml").is_file()
    assert (staged / "handlers" / "main.py").is_file()


def test_sealed_package_stage_uses_declared_identity_without_inventing_source_bytes(tmp_path):
    from adaos.services.artifact_pipeline.packages import build_artifact_package, ContentAddressedPackageStore
    source = tmp_path / 'source'
    (source / 'handlers').mkdir(parents=True)
    (source / 'skill.yaml').write_text('name: sealed_identity_skill\nversion: 1.0.0\nentry: handlers/main.py\n', encoding='utf-8')
    (source / 'handlers/main.py').write_text('def handle(): return True\n', encoding='utf-8')
    ref = ArtifactSourceRef(forge='test', repository='fixtures', revision='0' * 40, path_scope=('skills/sealed_identity_skill/',))
    package = build_artifact_package(source, kind='skill', source_ref=ref)
    store = ContentAddressedPackageStore(tmp_path / 'packages')
    store.put(package.archive_bytes)
    materialized = tmp_path / 'arbitrary-materialization-directory'
    store.materialize(package.ref.digest, materialized)
    manager = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    staged = manager._stage_skill_sources(materialized, SimpleNamespace(src_dir=tmp_path / 'slot/src'), sealed_source=True)
    assert staged.name == 'sealed_identity_skill'
    assert build_artifact_package(staged, kind='skill', source_ref=ref).ref.digest == package.ref.digest


def test_prepare_runtime_serializes_same_skill_candidate(monkeypatch) -> None:
    ctx = get_ctx()
    workspace_root = Path(ctx.paths.skills_dir())
    skill_name = "serialized_prepare_skill"
    skill_dir = workspace_root / skill_name
    runtime_root = workspace_root / ".runtime" / skill_name
    entered = threading.Event()
    release = threading.Event()
    overlap = threading.Event()
    guard = threading.Lock()
    active = 0
    original = SkillManager._stage_skill_sources

    try:
        (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
        (skill_dir / "handlers" / "main.py").write_text(
            "def handle(payload=None):\n    return payload or {}\n", encoding="utf-8"
        )
        (skill_dir / "skill.yaml").write_text(
            f"name: {skill_name}\nversion: 1.0.0\n", encoding="utf-8"
        )
        manager = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
        monkeypatch.setattr(
            manager,
            "_prepare_runtime_environment",
            lambda **_kwargs: (Path("python"), []),
        )

        def observed_stage(source, slot):
            nonlocal active
            with guard:
                active += 1
                if active > 1:
                    overlap.set()
                first = active == 1 and not entered.is_set()
            if first:
                entered.set()
                assert release.wait(timeout=5)
            try:
                return original(manager, source, slot)
            finally:
                with guard:
                    active -= 1

        monkeypatch.setattr(manager, "_stage_skill_sources", observed_stage)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                manager.prepare_runtime,
                skill_name,
                run_tests=False,
                preferred_slot="B",
            )
            assert entered.wait(timeout=5)
            second = pool.submit(
                manager.prepare_runtime,
                skill_name,
                run_tests=False,
                preferred_slot="B",
            )
            time.sleep(0.15)
            assert not overlap.is_set()
            release.set()
            assert first.result(timeout=10).slot == "B"
            assert second.result(timeout=10).slot == "B"
        staged = runtime_root / "v1.0" / "slots" / "B" / "src" / "skills" / skill_name
        assert (staged / "skill.yaml").is_file()
    finally:
        release.set()
        shutil.rmtree(skill_dir, ignore_errors=True)
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_slot_skill_env_uses_shared_runtime_store() -> None:
    ctx = get_ctx()
    skills_root = Path(ctx.paths.skills_dir())
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="demo_skill")
    env.prepare_version("1.0.0")

    slot = env.build_slot_paths("1.0.0", "A")

    assert slot.skill_env_path == env.data_root() / "db" / "skill_env.json"
    assert slot.skill_memory_path == slot.skill_env_path
    assert slot.legacy_skill_env_path == slot.runtime_dir / ".skill_env.json"
    assert slot.legacy_skill_memory_path == slot.runtime_dir / ".skill_memory.json"
    assert slot.data_root == env.version_root("1.0.0") / "data"
    assert slot.internal_data_dir == env.internal_root("1.0.0")
    assert slot.state_dir == env.state_dir("1.0.0")
    assert (
        slot.legacy_state_adoption_marker
        == env.version_root("1.0.0") / "legacy-state-adoption.json"
    )
    assert slot.state_dir.exists()
    assert slot.vendor_dir == env.version_root("1.0.0") / "vendor"
    assert slot.venv_dir == env.version_root("1.0.0") / "venv"


def test_patch_versions_share_minor_runtime_bucket() -> None:
    ctx = get_ctx()
    skills_root = Path(ctx.paths.skills_dir())
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="bucket_skill")

    env.prepare_version("0.1.0")

    assert env.version_root("0.1.0").name == "v0.1"
    assert env.version_root("0.1.1") == env.version_root("0.1.0")
    assert env.version_root("0.2.0").name == "v0.2"
    assert env.version_root("0.2.0") != env.version_root("0.1.0")
    assert env.version_root("1.0.0").name == "v1.0"


def test_version_root_does_not_resolve_filesystem_on_status_hot_path(
    monkeypatch, tmp_path: Path
) -> None:
    skills_root = tmp_path.resolve() / "skills"
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="status_skill")

    def fail_resolve(*_args, **_kwargs):
        raise AssertionError("version_root must not perform filesystem realpath work")

    monkeypatch.setattr(Path, "resolve", fail_resolve)

    assert env.version_root("1.2.3") == skills_root / ".runtime" / "status_skill" / "v1.2"


def test_preferred_activation_slot_skips_stale_patch_slot(tmp_path: Path) -> None:
    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    env = SkillRuntimeEnvironment(skills_root=tmp_path / "skills", skill_name="stale_patch_skill")
    env.prepare_version("0.1.8")
    env.set_active_slot("0.1.8", "A")

    slot = env.build_slot_paths("0.1.8", "A")
    slot.root.mkdir(parents=True, exist_ok=True)
    slot.resolved_manifest.write_text(
        json.dumps({"name": "stale_patch_skill", "version": "0.1.7"}),
        encoding="utf-8",
    )
    metadata = {
        "slots": {
            "A": {
                "version": "0.1.7",
                "resolved_manifest": str(slot.resolved_manifest),
            }
        },
        "history": {"last_install_slot": "A", "last_install_version": "0.1.7"},
    }

    assert mgr._preferred_activation_slot(env, "0.1.8", metadata) == "B"


@pytest.mark.parametrize('allow_prepare', [True, False])
def test_activate_runtime_reprepares_slot_from_different_core_identity(
    monkeypatch, tmp_path: Path, allow_prepare
) -> None:
    skill_name = "stale_core_skill"
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / skill_name
    (skill_dir / "handlers").mkdir(parents=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "def handle(payload=None):\n    return payload or {}\n",
        encoding="utf-8",
    )
    (skill_dir / "skill.yaml").write_text(
        f"name: {skill_name}\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name=skill_name)
    env.prepare_version("1.0.0")
    slot = env.build_slot_paths("1.0.0", "B")
    staged = slot.src_dir / "skills" / skill_name
    staged.mkdir(parents=True)
    slot.resolved_manifest.write_text(
        json.dumps({"name": skill_name, "version": "1.0.0"}),
        encoding="utf-8",
    )
    metadata = env.read_version_metadata("1.0.0")
    metadata.setdefault("slots", {})["B"] = {
        "version": "1.0.0",
        "resolved_manifest": str(slot.resolved_manifest),
        "source_manifest_digest": "sha256:" + "1" * 64,
        "preparation_identity": {
            "schema": "adaos.skill_runtime.preparation_identity.v1",
            "core_identity": "previous-core",
            "python_implementation": "cpython",
            "python_cache_tag": "cpython-311",
        },
    }
    env.write_version_metadata("1.0.0", metadata)

    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    monkeypatch.setattr(mgr, "_runtime_env", lambda _name: env)
    monkeypatch.setattr(
        mgr,
        "_resolve_runtime_update_source",
        lambda _name, **_kwargs: (skill_dir, "workspace"),
    )

    class ReprepareExpected(Exception):
        pass

    def _prepare(*_args, **_kwargs):
        raise ReprepareExpected

    monkeypatch.setattr(mgr, "prepare_runtime", _prepare)

    with pytest.raises(RuntimeError, match="skill_runtime_prepare_failed" if allow_prepare else "exact_runtime_candidate_not_prepared") as error:
        mgr.activate_runtime(
            skill_name,
            version="1.0.0",
            slot="B",
            source_manifest_digest="sha256:" + "1" * 64,
            allow_prepare=allow_prepare,
        )
    if allow_prepare:
        assert isinstance(error.value.__cause__, ReprepareExpected)


def test_activate_dev_runtime_uses_manifest_version_and_reprepares_stale_patch_slot(
    monkeypatch, tmp_path: Path
) -> None:
    skill_name = "dev_patch_skill"
    dev_root = tmp_path / "skills"
    skill_dir = dev_root / skill_name
    skill_dir.mkdir(parents=True)
    (skill_dir / "skill.yaml").write_text(
        f"name: {skill_name}\nversion: '0.1.2'\n",
        encoding="utf-8",
    )

    env = SkillRuntimeEnvironment(skills_root=dev_root, skill_name=skill_name)
    env.prepare_version("0.1.0")
    env.set_active_slot("0.1.0", "A")
    stale_slot = env.build_slot_paths("0.1.0", "B")
    stale_source = stale_slot.src_dir / "skills" / skill_name
    stale_source.mkdir(parents=True)
    stale_slot.resolved_manifest.write_text(
        json.dumps({"name": skill_name, "version": "0.1.0"}),
        encoding="utf-8",
    )
    metadata = env.read_version_metadata("0.1.0")
    metadata.setdefault("slots", {})["B"] = {
        "version": "0.1.0",
        "resolved_manifest": str(stale_slot.resolved_manifest),
    }
    env.write_version_metadata("0.1.0", metadata)

    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    mgr.ctx = SimpleNamespace(paths=SimpleNamespace(dev_skills_dir=lambda: dev_root))
    prepared: list[tuple[str, str, str]] = []

    def _prepare(name: str, *, version_override: str, run_tests: bool, preferred_slot: str):
        prepared.append((name, version_override, preferred_slot))
        slot = env.build_slot_paths(version_override, preferred_slot)
        source = slot.src_dir / "skills" / name
        source.mkdir(parents=True, exist_ok=True)
        (source / "skill.yaml").write_text(
            f"name: {name}\nversion: '{version_override}'\n",
            encoding="utf-8",
        )
        slot.resolved_manifest.write_text(
            json.dumps({"name": name, "version": version_override}),
            encoding="utf-8",
        )
        refreshed = env.read_version_metadata(version_override)
        refreshed.setdefault("slots", {})[preferred_slot] = {
            "version": version_override,
            "resolved_manifest": str(slot.resolved_manifest),
        }
        env.write_version_metadata(version_override, refreshed)
        return SimpleNamespace()

    monkeypatch.setattr(mgr, "prepare_dev_runtime", _prepare)
    monkeypatch.setattr(mgr, "_ensure_core_compatible", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mgr, "_slot_lifecycle_state", lambda **_kwargs: {})
    monkeypatch.setattr(
        mgr,
        "_invoke_slot_lifecycle_hook",
        lambda **_kwargs: {"ok": True, "skipped": True},
    )
    monkeypatch.setattr(mgr, "_prune_runtime_history", lambda **_kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **_kwargs: None)

    activated_slot = mgr.activate_dev_runtime(skill_name)

    assert activated_slot == "B"
    assert prepared == [(skill_name, "0.1.2", "B")]
    active_manifest = json.loads(
        env.build_slot_paths("0.1.2", activated_slot).resolved_manifest.read_text(encoding="utf-8")
    )
    assert active_manifest["version"] == "0.1.2"


def test_activate_dev_runtime_reprepares_when_source_tree_changes(
    monkeypatch, tmp_path: Path
) -> None:
    skill_name = "changed_dev_skill"
    dev_root = tmp_path / "skills"
    skill_dir = dev_root / skill_name
    handlers_dir = skill_dir / "handlers"
    handlers_dir.mkdir(parents=True)
    (skill_dir / "skill.yaml").write_text(
        f"name: {skill_name}\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    (handlers_dir / "main.py").write_text("VALUE = 'new'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=dev_root, skill_name=skill_name)
    env.prepare_version("1.0.0")
    env.set_active_slot("1.0.0", "A")
    stale_slot = env.build_slot_paths("1.0.0", "B")
    stale_source = stale_slot.src_dir / "skills" / skill_name
    (stale_source / "handlers").mkdir(parents=True)
    (stale_source / "handlers" / "main.py").write_text(
        "VALUE = 'old'\n", encoding="utf-8"
    )
    stale_slot.resolved_manifest.write_text(
        json.dumps({"name": skill_name, "version": "1.0.0"}),
        encoding="utf-8",
    )
    metadata = env.read_version_metadata("1.0.0")
    metadata.setdefault("slots", {})["B"] = {
        "version": "1.0.0",
        "resolved_manifest": str(stale_slot.resolved_manifest),
        "source_manifest_digest": "sha256:" + "0" * 64,
        "preparation_identity": skill_manager_module._runtime_preparation_identity(
            dev=True
        ),
    }
    env.write_version_metadata("1.0.0", metadata)

    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    mgr.ctx = SimpleNamespace(paths=SimpleNamespace(dev_skills_dir=lambda: dev_root))
    prepared: list[tuple[str, str, str]] = []

    def _prepare(name: str, *, version_override: str, run_tests: bool, preferred_slot: str):
        prepared.append((name, version_override, preferred_slot))
        slot = env.build_slot_paths(version_override, preferred_slot)
        source = slot.src_dir / "skills" / name
        source.mkdir(parents=True, exist_ok=True)
        (source / "skill.yaml").write_text(
            f"name: {name}\nversion: '{version_override}'\n",
            encoding="utf-8",
        )
        slot.resolved_manifest.write_text(
            json.dumps({"name": name, "version": version_override}),
            encoding="utf-8",
        )
        refreshed = env.read_version_metadata(version_override)
        refreshed.setdefault("slots", {})[preferred_slot] = {
            "version": version_override,
            "resolved_manifest": str(slot.resolved_manifest),
        }
        env.write_version_metadata(version_override, refreshed)
        return SimpleNamespace()

    monkeypatch.setattr(mgr, "prepare_dev_runtime", _prepare)
    monkeypatch.setattr(mgr, "_ensure_core_compatible", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mgr, "_slot_lifecycle_state", lambda **_kwargs: {})
    monkeypatch.setattr(
        mgr,
        "_invoke_slot_lifecycle_hook",
        lambda **_kwargs: {"ok": True, "skipped": True},
    )
    monkeypatch.setattr(mgr, "_prune_runtime_history", lambda **_kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **_kwargs: None)

    activated_slot = mgr.activate_dev_runtime(skill_name, slot="B")

    assert activated_slot == "B"
    assert prepared == [(skill_name, "1.0.0", "B")]


def test_activate_dev_runtime_prepares_changed_source_in_inactive_slot(
    monkeypatch, tmp_path: Path
) -> None:
    skill_name = "active_changed_dev_skill"
    dev_root = tmp_path / "skills"
    skill_dir = dev_root / skill_name
    handlers_dir = skill_dir / "handlers"
    handlers_dir.mkdir(parents=True)
    (skill_dir / "skill.yaml").write_text(
        f"name: {skill_name}\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    (handlers_dir / "main.py").write_text("VALUE = 'new'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=dev_root, skill_name=skill_name)
    env.prepare_version("1.0.0")
    env.set_active_slot("1.0.0", "A")
    active_slot = env.build_slot_paths("1.0.0", "A")
    active_source = active_slot.src_dir / "skills" / skill_name
    active_source.mkdir(parents=True)
    (active_source / "skill.yaml").write_text(
        f"name: {skill_name}\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    active_slot.resolved_manifest.write_text(
        json.dumps({"name": skill_name, "version": "1.0.0"}),
        encoding="utf-8",
    )
    metadata = env.read_version_metadata("1.0.0")
    metadata.setdefault("slots", {})["A"] = {
        "version": "1.0.0",
        "resolved_manifest": str(active_slot.resolved_manifest),
        "source_manifest_digest": "sha256:" + "0" * 64,
        "preparation_identity": skill_manager_module._runtime_preparation_identity(
            dev=True
        ),
    }
    metadata.setdefault("history", {})["last_install_slot"] = "A"
    env.write_version_metadata("1.0.0", metadata)

    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    mgr.ctx = SimpleNamespace(paths=SimpleNamespace(dev_skills_dir=lambda: dev_root))
    prepared: list[str] = []

    def _prepare(name: str, *, version_override: str, run_tests: bool, preferred_slot: str):
        prepared.append(preferred_slot)
        target = env.build_slot_paths(version_override, preferred_slot)
        target_source = target.src_dir / "skills" / name
        target_source.mkdir(parents=True, exist_ok=True)
        (target_source / "skill.yaml").write_text(
            f"name: {name}\nversion: '{version_override}'\n",
            encoding="utf-8",
        )
        target.resolved_manifest.write_text(
            json.dumps({"name": name, "version": version_override}),
            encoding="utf-8",
        )
        refreshed = env.read_version_metadata(version_override)
        refreshed.setdefault("slots", {})[preferred_slot] = {
            "version": version_override,
            "resolved_manifest": str(target.resolved_manifest),
        }
        env.write_version_metadata(version_override, refreshed)
        return SimpleNamespace()

    monkeypatch.setattr(mgr, "prepare_dev_runtime", _prepare)
    monkeypatch.setattr(mgr, "_ensure_core_compatible", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mgr, "_slot_lifecycle_state", lambda **_kwargs: {})
    monkeypatch.setattr(
        mgr,
        "_invoke_slot_lifecycle_hook",
        lambda **_kwargs: {"ok": True, "skipped": True},
    )
    monkeypatch.setattr(mgr, "_prune_runtime_history", lambda **_kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **_kwargs: None)

    activated_slot = mgr.activate_dev_runtime(skill_name)

    assert activated_slot == "B"
    assert prepared == ["B"]


def test_mount_dev_runtime_reuses_matching_active_slot_without_lifecycle(
    monkeypatch, tmp_path: Path
) -> None:
    skill_name = "mounted_dev_skill"
    dev_root = tmp_path / "skills"
    skill_dir = dev_root / skill_name
    skill_dir.mkdir(parents=True)
    (skill_dir / "skill.yaml").write_text(
        f"name: {skill_name}\nversion: '1.0.0'\n",
        encoding="utf-8",
    )

    env = SkillRuntimeEnvironment(skills_root=dev_root, skill_name=skill_name)
    env.prepare_version("1.0.0")
    slot = env.build_slot_paths("1.0.0", "A")
    slot_source = slot.src_dir / "skills" / skill_name
    slot_source.mkdir(parents=True)
    (slot_source / "skill.yaml").write_text(
        f"name: {skill_name}\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    slot.resolved_manifest.write_text(
        json.dumps({"name": skill_name, "version": "1.0.0"}),
        encoding="utf-8",
    )
    metadata = env.read_version_metadata("1.0.0")
    metadata.setdefault("slots", {})["A"] = {
        "version": "1.0.0",
        "resolved_manifest": str(slot.resolved_manifest),
        "source_manifest_digest": skill_manager_module.source_tree_digest(
            skill_dir,
            excluded_dirs=frozenset({".runtime"}),
        ),
        "preparation_identity": skill_manager_module._runtime_preparation_identity(
            dev=True
        ),
    }
    env.write_version_metadata("1.0.0", metadata)
    env.set_active_slot("1.0.0", "A")
    env.active_version_marker().write_text("1.0.0", encoding="utf-8")
    env.record_active_selection(
        "1.0.0",
        "A",
        previous_version=None,
        previous_slot=None,
    )

    mgr = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    mgr.ctx = SimpleNamespace(paths=SimpleNamespace(dev_skills_dir=lambda: dev_root))
    loaded: list[tuple[str, Path, bool]] = []
    monkeypatch.setattr(mgr, "_runtime_env_dev", lambda _name: env)
    monkeypatch.setattr(mgr, "_ensure_core_compatible", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        mgr,
        "_load_runtime_declarations",
        lambda name, _manifest, *, artifact_root, dev: loaded.append((name, artifact_root, dev)),
    )
    monkeypatch.setattr(
        mgr,
        "activate_dev_runtime",
        lambda *_args, **_kwargs: pytest.fail("matching runtime must not reactivate"),
    )

    with monkeypatch.context() as patch:
        patch.setattr(
            skill_manager_module,
            "source_tree_digest",
            lambda *_args, **_kwargs: pytest.fail(
                "catalog admission must not rehash executable source"
            ),
        )
        patch.setattr(
            mgr,
            "_ensure_core_compatible",
            lambda *_args, **_kwargs: pytest.fail(
                "matching preparation identity already proves catalog compatibility"
            ),
        )
        assert mgr.admit_dev_catalog_dependency(skill_name) == "A"
    assert mgr.admit_dev_runtime(skill_name) == "A"
    assert loaded == []
    assert mgr.mount_dev_runtime(skill_name) == "A"
    assert loaded == [(skill_name, slot_source, True)]


def test_internal_data_is_shared_inside_runtime_bucket() -> None:
    ctx = get_ctx()
    skills_root = Path(ctx.paths.skills_dir())
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="internal_data_skill")
    env.prepare_version("1.0.0")

    slot_a = env.build_slot_paths("1.0.0", "A")
    slot_b = env.build_slot_paths("1.0.1", "B")

    assert slot_a.internal_data_dir == slot_b.internal_data_dir
    assert slot_a.internal_data_dir == env.version_root("1.0.0") / "data" / "internal"
    assert slot_a.internal_data_dir.exists()


def test_vendor_and_venv_are_shared_inside_runtime_bucket() -> None:
    ctx = get_ctx()
    skills_root = Path(ctx.paths.skills_dir())
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="deps_bucket_skill")
    env.prepare_version("2.3.0")

    slot_a = env.build_slot_paths("2.3.0", "A")
    slot_b = env.build_slot_paths("2.3.4", "B")

    assert slot_a.vendor_dir == slot_b.vendor_dir
    assert slot_a.venv_dir == slot_b.venv_dir
    assert slot_a.vendor_dir == env.version_root("2.3.0") / "vendor"
    assert slot_a.venv_dir == env.version_root("2.3.0") / "venv"


def test_prepare_runtime_preserves_browser_contract_fields(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    workspace_root = Path(ctx.paths.skills_dir())
    skill_name = "contract_skill"
    skill_dir = workspace_root / skill_name
    runtime_root = workspace_root / ".runtime" / skill_name
    try:
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
        (skill_dir / "handlers" / "main.py").write_text(
            "from adaos.sdk.core.decorators import tool\n\n"
            "@tool\n"
            "def refresh(webspace_id=None):\n"
            "    return {'ok': True, 'status': 'refreshed', 'receiver': 'contract.state'}\n",
            encoding="utf-8",
        )
        (skill_dir / "skill.yaml").write_text(
            "\n".join(
                [
                    "name: contract_skill",
                    "version: 0.1.0",
                    "entry: handlers/main.py",
                    "webui:",
                    "  file: webui.json",
                    "activation:",
                    "  mode: lazy",
                    "tools:",
                    "- name: refresh",
                    "  entry: handlers.main:refresh",
                    "  input_schema:",
                    "    type: object",
                    "  output_schema:",
                    "    type: object",
                    "    required: [ok, status, receiver]",
                    "data_routes:",
                    "- surface: modal:contract",
                    "  route: stream",
                    "  receiver: contract.state",
                    "memory_budget:",
                    "  expected_rss_mb: 32",
                    "  caches:",
                    "  - name: contract.snapshot",
                    "    max_items: 1",
                    "data_projections:",
                    "- scope: subnet",
                    "  slot: contract.snapshot",
                    "  targets:",
                    "  - backend: yjs",
                    "    path: data/contract",
                    "lifecycle:",
                    "  dispose: dispose",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        webui_text = json.dumps(
            {"webio": {"receivers": {"contract.webui": {"mode": "replace"}}}},
            indent=2,
        )
        (skill_dir / "webui.json").write_text(webui_text, encoding="utf-8")

        mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
        monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))

        result = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
        resolved = json.loads(Path(result.resolved_manifest).read_text(encoding="utf-8"))
        staged_root = Path(resolved["source"])

        assert resolved["webui"]["file"] == "webui.json"
        assert resolved["activation"]["mode"] == "lazy"
        assert resolved["data_routes"][0]["receiver"] == "contract.state"
        assert resolved["data_projections"][0]["slot"] == "contract.snapshot"
        assert resolved["memory_budget"]["expected_rss_mb"] == 32
        assert resolved["lifecycle"]["dispose"] == "dispose"
        assert resolved["tools"]["refresh"]["schema"]["output"]["required"] == ["ok", "status", "receiver"]
        assert (staged_root / "skill.yaml").read_bytes() == (skill_dir / "skill.yaml").read_bytes()
        assert (staged_root / "webui.json").read_text(encoding="utf-8") == webui_text
    finally:
        shutil.rmtree(skill_dir, ignore_errors=True)
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_prepare_runtime_preserves_service_contract_fields(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    workspace_root = Path(ctx.paths.skills_dir())
    skill_name = "service_contract_skill"
    skill_dir = workspace_root / skill_name
    runtime_root = workspace_root / ".runtime" / skill_name
    try:
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
        (skill_dir / "handlers" / "main.py").write_text("def handle(topic, payload):\n    return {'ok': True}\n", encoding="utf-8")
        (skill_dir / "skill.yaml").write_text(
            "\n".join(
                [
                    "name: service_contract_skill",
                    "version: 0.1.0",
                    "runtime:",
                    "  kind: service",
                    "  env:",
                    "    mode: venv",
                    "    python: '3.11'",
                    "service:",
                    "  host: 127.0.0.1",
                    "  port: 19091",
                    "  command:",
                    "  - -m",
                    "  - handlers.main",
                    "  dependencies:",
                    "  - demo-heavy==1.0.0",
                    "tools: []",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
        monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))

        result = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
        resolved = json.loads(Path(result.resolved_manifest).read_text(encoding="utf-8"))

        assert resolved["runtime"]["kind"] == "service"
        assert resolved["runtime"]["env"] == {"mode": "venv", "python": "3.11"}
        assert resolved["runtime"]["src"].replace("\\", "/").endswith("/slots/A/src")
        assert resolved["service"]["port"] == 19091
        assert resolved["service"]["dependencies"] == ["demo-heavy==1.0.0"]
        assert "dependencies" not in resolved
    finally:
        shutil.rmtree(skill_dir, ignore_errors=True)
        shutil.rmtree(runtime_root, ignore_errors=True)


def test_sync_skill_env_merges_template_legacy_and_store(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    workspace_root = Path(ctx.paths.skills_dir())
    skills_root = Path(ctx.paths.skills_dir())
    skill_name = "merge_skill"
    skill_dir = workspace_root / skill_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / ".skill_env.json").write_text(
        json.dumps({"defaults": {"city": "Moscow"}, "ui": {"theme": "light"}}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (skill_dir / ".skill_memory.json").write_text(
        json.dumps({"memory": {"recent": ["weather"]}}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name=skill_name)
    env.prepare_version("1.2.0")
    slot = env.build_slot_paths("1.2.0", "A")
    staged_skill_root = slot.src_dir / "skills" / skill_name
    staged_skill_root.mkdir(parents=True, exist_ok=True)
    (slot.legacy_skill_env_path).write_text(
        json.dumps({"ui": {"expanded": True}, "state": {"last": "legacy"}}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    env.skill_env_store_path().parent.mkdir(parents=True, exist_ok=True)
    env.skill_env_store_path().write_text(
        json.dumps({"ui": {"theme": "dark"}, "state": {"authoritative": True}}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    mgr._sync_skill_env(env=env, skill_dir=skill_dir, slot=slot)

    merged = json.loads(env.skill_env_store_path().read_text(encoding="utf-8"))
    assert merged["defaults"]["city"] == "Moscow"
    assert merged["memory"]["recent"] == ["weather"]
    assert merged["ui"]["theme"] == "dark"
    assert merged["ui"]["expanded"] is True
    assert merged["state"]["last"] == "legacy"
    assert merged["state"]["authoritative"] is True


def test_skill_memory_and_skill_env_share_same_store(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    previous = ctx.skill_ctx.get()
    ctx.skill_ctx.clear()
    env_path = tmp_path / "db" / "skill_env.json"
    legacy_memory = tmp_path / ".skill_memory.json"
    legacy_memory.write_text(json.dumps({"seed": 7}, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(env_path))
    monkeypatch.delenv("ADAOS_SKILL_MEMORY_PATH", raising=False)

    try:
        assert read_env()["seed"] == 7
        assert skill_memory_get("seed") == 7

        set_env("alpha", {"enabled": True})
        assert skill_memory_get("alpha") == {"enabled": True}

        skill_memory_set("beta", 42)
        assert get_env("beta") == 42
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_async_skill_memory_keeps_context_and_moves_io_off_loop(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    previous = ctx.skill_ctx.get()
    ctx.skill_ctx.clear()
    skill_dir = tmp_path / "skills" / "demo_skill"
    skill_dir.mkdir(parents=True)
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(tmp_path / "skill_env.json"))

    ctx.skill_ctx.set("demo_skill", skill_dir)
    try:
        asyncio.run(skill_memory_async_set("status", {"ready": True}))
        value = asyncio.run(skill_memory_async_get("status", {}))
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)

    assert value == {"ready": True}


def test_sync_skill_env_io_is_rejected_on_event_loop(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    previous = ctx.skill_ctx.get()
    ctx.skill_ctx.clear()
    env_path = tmp_path / "skill_env.json"
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(env_path))
    skill_env_module.reset_skill_env_io_guard_runtime()

    async def _run() -> None:
        operations = (
            (lambda: skill_env_module.skill_env_path(), "skill_env_path"),
            (lambda: skill_env_module.read_env(), "read_env"),
            (lambda: skill_env_module.write_env({"value": 1}), "write_env"),
            (lambda: skill_env_module.set_env("value", 1), "set_env"),
            (lambda: skill_env_module.delete_env("value"), "delete_env"),
        )
        for operation, name in operations:
            with pytest.raises(RuntimeError, match="cannot run on an asyncio event loop"):
                operation()
            assert skill_env_module.skill_env_io_guard_snapshot()["last_operation"] == name

    try:
        asyncio.run(_run())
        snapshot = skill_env_module.skill_env_io_guard_snapshot()
        assert snapshot["rejected_total"] == 5
        assert snapshot["rejected_by_operation"] == {
            "delete_env": 1,
            "read_env": 1,
            "set_env": 1,
            "skill_env_path": 1,
            "write_env": 1,
        }
        assert not env_path.exists()
    finally:
        skill_env_module.reset_skill_env_io_guard_runtime()
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_async_skill_env_operations_remain_supported(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    previous = ctx.skill_ctx.get()
    ctx.skill_ctx.clear()
    env_path = tmp_path / "skill_env.json"
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(env_path))
    skill_env_module.reset_skill_env_io_guard_runtime()

    async def _run() -> dict:
        await skill_env_module.async_write_env({"seed": 1})
        await skill_env_module.async_set_env("value", 2)
        value = await skill_env_module.async_get_env("value")
        await skill_env_module.async_delete_env("seed")
        assert value == 2
        return await skill_env_module.async_read_env()

    try:
        assert asyncio.run(_run()) == {"value": 2}
        assert skill_env_module.skill_env_io_guard_snapshot()["rejected_total"] == 0
    finally:
        skill_env_module.reset_skill_env_io_guard_runtime()
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_skill_env_does_not_rewrite_merged_legacy_state_on_every_read(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    previous = ctx.skill_ctx.get()
    ctx.skill_ctx.clear()
    env_path = tmp_path / "runtime" / "data" / "db" / "skill_env.json"
    legacy_path = env_path.parent / ".skill_env.json"
    env_path.parent.mkdir(parents=True)
    env_path.write_text(json.dumps({"current": 2}), encoding="utf-8")
    legacy_path.write_text(json.dumps({"legacy": 1}), encoding="utf-8")
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(env_path))
    skill_env_module.reset_skill_env_io_guard_runtime()

    try:
        first = skill_env_module.read_env()
        first_inode = env_path.stat().st_ino
        second = skill_env_module.read_env()
        second_inode = env_path.stat().st_ino
        snapshot = skill_env_module.skill_env_io_guard_snapshot()
    finally:
        skill_env_module.reset_skill_env_io_guard_runtime()
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)

    assert first == second == {"legacy": 1, "current": 2}
    assert first_inode == second_inode
    assert snapshot["read_total"] == 2
    assert snapshot["write_total"] == 1
    assert snapshot["legacy_merge_total"] == 1


def test_skill_env_skips_semantically_identical_writes(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    previous = ctx.skill_ctx.get()
    ctx.skill_ctx.clear()
    env_path = tmp_path / "skill_env.json"
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(env_path))
    skill_env_module.reset_skill_env_io_guard_runtime()

    try:
        skill_env_module.write_env({"state": {"ready": True}})
        first_inode = env_path.stat().st_ino
        skill_env_module.write_env({"state": {"ready": True}})
        skill_env_module.set_env("state", {"ready": True})
        second_inode = env_path.stat().st_ino
        snapshot = skill_env_module.skill_env_io_guard_snapshot()
    finally:
        skill_env_module.reset_skill_env_io_guard_runtime()
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)

    assert first_inode == second_inode
    assert snapshot["write_total"] == 1
    assert snapshot["write_skipped_total"] == 2
    assert snapshot["write_bytes_total"] > 0


def test_skill_memory_concurrent_writes_share_atomic_store(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    previous = ctx.skill_ctx.get()
    ctx.skill_ctx.clear()
    env_path = tmp_path / "db" / "skill_env.json"
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(env_path))
    monkeypatch.delenv("ADAOS_SKILL_MEMORY_PATH", raising=False)

    def _write(index: int) -> None:
        skill_memory_set(f"k{index}", {"value": index})

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_write, range(32)))

        payload = read_env()
        for index in range(32):
            assert payload[f"k{index}"] == {"value": index}
        assert not list(env_path.parent.glob("*.tmp"))
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_skill_env_prefers_ctx_runtime_path_over_env_var(monkeypatch) -> None:
    ctx = get_ctx()
    skills_root = Path(ctx.paths.skills_dir())
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="ctx_pref_skill")
    env.prepare_version("3.0.0")
    slot = env.build_slot_paths("3.0.0", "A")
    staged_skill_root = slot.src_dir / "skills" / "ctx_pref_skill"
    staged_skill_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ADAOS_SKILL_ENV_PATH", str(Path(ctx.paths.skills_dir()) / "ctx_pref_skill" / ".skill_env.json"))
    monkeypatch.delenv("ADAOS_SKILL_MEMORY_PATH", raising=False)

    previous = ctx.skill_ctx.get()
    assert ctx.skill_ctx.set("ctx_pref_skill", staged_skill_root)
    try:
        assert skill_env_path() == env.skill_env_store_path()
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_skill_data_root_prefers_explicit_owner_scoped_execution_root(
    monkeypatch, tmp_path: Path
) -> None:
    explicit = tmp_path / "dev-slot" / "data"
    monkeypatch.setenv("ADAOS_SKILL_INTERNAL_DATA_ROOT", str(explicit))

    assert skill_data_root_path() == explicit.resolve()
    assert not explicit.exists()
    assert skill_data_root() == explicit.resolve()
    assert explicit.is_dir()


def test_preview_binding_overrides_runtime_data_paths_without_process_env(
    monkeypatch, tmp_path: Path
) -> None:
    from adaos.sdk.data.preview_binding import _bind_preview_data_binding

    preview_root = tmp_path / "builder-preview" / "data"
    monkeypatch.setenv(
        "ADAOS_SKILL_ENV_PATH", str(tmp_path / "ordinary" / "db" / "skill_env.json")
    )

    with _bind_preview_data_binding(
        {
            "profile_id": "fixture",
            "mode": "fixture",
            "_data_root": str(preview_root),
        }
    ):
        assert skill_data_root_path() == preview_root.resolve()
        assert skill_env_path() == preview_root.resolve() / "db" / "skill_env.json"

    assert skill_data_root_path() != preview_root.resolve()


def test_skill_data_root_follows_ctx_runtime_bucket(monkeypatch) -> None:
    ctx = get_ctx()
    skills_root = Path(ctx.paths.skills_dir())
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="data_root_skill")
    env.prepare_version("4.2.0")
    slot = env.build_slot_paths("4.2.0", "A")
    staged_skill_root = slot.src_dir / "skills" / "data_root_skill"
    staged_skill_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("ADAOS_SKILL_INTERNAL_DATA_ROOT", raising=False)

    previous = ctx.skill_ctx.get()
    assert ctx.skill_ctx.set("data_root_skill", staged_skill_root)
    try:
        assert skill_data_root() == env.data_root("4.2.0")
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_skill_data_root_runtime_context_ignores_foreign_process_env(
    monkeypatch, tmp_path: Path
) -> None:
    ctx = get_ctx()
    skills_root = Path(ctx.paths.skills_dir())
    env = SkillRuntimeEnvironment(skills_root=skills_root, skill_name="context_owner")
    env.prepare_version("4.3.0")
    slot = env.build_slot_paths("4.3.0", "A")
    staged_skill_root = slot.src_dir / "skills" / "context_owner"
    staged_skill_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv(
        "ADAOS_SKILL_INTERNAL_DATA_ROOT", str(tmp_path / "foreign-owner" / "data")
    )

    previous = ctx.skill_ctx.get()
    assert ctx.skill_ctx.set("context_owner", staged_skill_root)
    try:
        assert skill_data_root_path() == env.data_root("4.3.0")
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_skill_data_root_workspace_source_context_ignores_foreign_process_env(
    monkeypatch, tmp_path: Path
) -> None:
    ctx = get_ctx()
    dev_skills_root = Path(ctx.paths.skills_dir())
    skill_name = "source_context_owner"
    source_skill_root = dev_skills_root / skill_name
    source_skill_root.mkdir(parents=True, exist_ok=True)
    runtime_root = dev_skills_root / ".runtime" / skill_name
    runtime_root.mkdir(parents=True, exist_ok=True)
    (runtime_root / "current_version").write_text("4.4.0", encoding="utf-8")
    monkeypatch.setenv(
        "ADAOS_SKILL_INTERNAL_DATA_ROOT", str(tmp_path / "foreign-owner" / "data")
    )

    previous = ctx.skill_ctx.get()
    assert ctx.skill_ctx.set(skill_name, source_skill_root)
    try:
        assert skill_data_root_path() == runtime_root / "v4.4" / "data"
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_skill_env_workspace_context_uses_runtime_store_without_prepared_runtime(monkeypatch) -> None:
    ctx = get_ctx()
    workspace_root = Path(ctx.paths.skills_dir())
    runtime_root = Path(ctx.paths.skills_dir())
    skill_dir = workspace_root / "workspace_only_skill"
    skill_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.delenv("ADAOS_SKILL_ENV_PATH", raising=False)
    monkeypatch.delenv("ADAOS_SKILL_MEMORY_PATH", raising=False)

    previous = ctx.skill_ctx.get()
    assert ctx.skill_ctx.set("workspace_only_skill", skill_dir)
    try:
        assert skill_env_path() == runtime_root / ".runtime" / "workspace_only_skill" / "v0.0" / "data" / "db" / "skill_env.json"
    finally:
        if previous is None:
            ctx.skill_ctx.clear()
        else:
            ctx.skill_ctx.set(previous.name, previous.path)


def test_run_dev_tool_respects_timeout(monkeypatch, tmp_path: Path) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_dir = tmp_path / "skills" / "slow_skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "resolved.manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "source": str(skill_dir),
                "version": "1.0.0",
                "slot": "A",
                "tools": {
                    "slow_tool": {
                        "callable": "slow_tool",
                        "timeout_seconds": 0.01,
                    }
                },
                "runtime": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _FakeEnv:
        def __init__(self, root: Path) -> None:
            self._root = root

        def data_root(self) -> Path:
            return self._root / "data"

        def build_slot_paths(self, _version: str | None, slot_name: str | None) -> SimpleNamespace:
            runtime_root = self._root / "runtime" / str(slot_name or "A")
            runtime_root.mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(
                data_root=self.data_root(),
                skill_env_path=runtime_root / "skill_env.json",
                skill_memory_path=runtime_root / "skill_memory.json",
            )

    monkeypatch.setattr(
        mgr,
        "dev_runtime_status",
        lambda _name: {
            "version": "1.0.0",
            "active_slot": "A",
            "resolved_manifest": str(manifest_path),
            "ready": True,
        },
    )
    monkeypatch.setattr(mgr, "_runtime_env_dev", lambda _name: _FakeEnv(tmp_path))
    monkeypatch.setattr(mgr, "_persist_skill_env", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(skill_manager_module, "execute_tool", lambda *_args, **_kwargs: (time.sleep(0.05), {"ok": True})[1])

    try:
        mgr.run_dev_tool("slow_skill", "slow_tool", {})
    except TimeoutError as exc:
        assert "timed out" in str(exc)
    else:  # pragma: no cover - regression guard
        raise AssertionError("expected run_dev_tool() to respect timeout_seconds")


def test_run_dev_ui_navigation_oneshot_stays_on_caller_thread(monkeypatch, tmp_path: Path) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_dir = tmp_path / "skills" / "navigation_skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = tmp_path / "resolved.manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "source": str(skill_dir),
                "version": "1.0.0",
                "slot": "A",
                "tools": {
                    "select_preview": {
                        "callable": "select_preview",
                        "side_effects": "ui_navigation",
                        "timeout_seconds": 120,
                    }
                },
                "runtime": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class _FakeEnv:
        def __init__(self, root: Path) -> None:
            self._root = root

        def data_root(self) -> Path:
            return self._root / "data"

        def build_slot_paths(self, _version: str | None, slot_name: str | None) -> SimpleNamespace:
            runtime_root = self._root / "runtime" / str(slot_name or "A")
            runtime_root.mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(
                data_root=self.data_root(),
                skill_env_path=runtime_root / "skill_env.json",
                skill_memory_path=runtime_root / "skill_memory.json",
            )

    monkeypatch.setattr(
        mgr,
        "dev_runtime_status",
        lambda _name: {
            "version": "1.0.0",
            "active_slot": "A",
            "resolved_manifest": str(manifest_path),
            "ready": True,
        },
    )
    monkeypatch.setattr(mgr, "_runtime_env_dev", lambda _name: _FakeEnv(tmp_path))
    monkeypatch.setattr(mgr, "_persist_skill_env", lambda *_args, **_kwargs: None)
    observed_threads: list[int] = []

    def _execute(*_args, **_kwargs):
        observed_threads.append(threading.get_ident())
        return {"thread": threading.get_ident()}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _execute)
    monkeypatch.setenv("ADAOS_DEV_TOOL_EXECUTION_MODE", "oneshot")

    caller_thread = threading.get_ident()
    result = mgr.run_dev_tool("navigation_skill", "select_preview", {})

    assert observed_threads == [caller_thread]
    assert result == {"thread": caller_thread}


def test_run_tool_resolves_async_tool_before_context_cleanup(tmp_path: Path, monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "async_tool_skill"
    manifest_path = tmp_path / "manifest.json"
    skill_dir = tmp_path / "src" / "skills" / skill_name
    skill_dir.mkdir(parents=True)
    manifest_path.write_text(
        json.dumps(
            {
                "name": skill_name,
                "version": "1.0.0",
                "slot": "A",
                "source": str(skill_dir),
                "runtime": {},
                "tools": {"prepare": {"module": "handlers.main", "callable": "prepare"}},
                "default_tool": "prepare",
            }
        ),
        encoding="utf-8",
    )

    class _FakeEnv:
        def __init__(self, root: Path) -> None:
            self._root = root

        def data_root(self) -> Path:
            return self._root / "data"

        def build_slot_paths(self, _version: str | None, slot_name: str | None) -> SimpleNamespace:
            runtime_root = self._root / "runtime" / str(slot_name or "A")
            runtime_root.mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(
                skill_env_path=runtime_root / "skill_env.json",
                skill_memory_path=runtime_root / "skill_memory.json",
                data_root=self._root / "data",
            )

    async def _async_result() -> dict[str, object]:
        current = ctx.skill_ctx.get()
        return {
            "ok": True,
            "skill": current.name if current else None,
            "env_active": bool(os.environ.get("ADAOS_SKILL_ENV_PATH")),
        }

    def _fake_execute_tool(*_args, **_kwargs):
        return _async_result()

    monkeypatch.setattr(
        mgr,
        "runtime_status",
        lambda _name: {
            "version": "1.0.0",
            "active_slot": "A",
            "resolved_manifest": str(manifest_path),
            "ready": True,
        },
    )
    monkeypatch.setattr(mgr, "_runtime_env", lambda _name: _FakeEnv(tmp_path))
    monkeypatch.setattr(mgr, "_persist_skill_env", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(skill_manager_module, "_admit_skill_tool_yjs_work", lambda *_args, **_kwargs: {"allowed": True})
    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    result = mgr.run_tool(skill_name, "prepare", {})

    assert result == {"ok": True, "skill": skill_name, "env_active": True}


def test_run_tool_timeout_does_not_wait_for_stuck_worker(monkeypatch, tmp_path: Path) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "timeout_worker_skill"
    skill_dir = tmp_path / "src" / "skills" / skill_name
    skill_dir.mkdir(parents=True)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "name": skill_name,
                "version": "1.0.0",
                "slot": "A",
                "source": str(skill_dir),
                "runtime": {},
                "tools": {
                    "hang": {
                        "module": "handlers.main",
                        "callable": "hang",
                        "timeout_seconds": 0.05,
                    }
                },
                "default_tool": "hang",
            }
        ),
        encoding="utf-8",
    )

    class _FakeEnv:
        def data_root(self) -> Path:
            return tmp_path / "data"

        def build_slot_paths(self, _version: str | None, slot_name: str | None) -> SimpleNamespace:
            runtime_root = tmp_path / "runtime" / str(slot_name or "A")
            runtime_root.mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(
                skill_env_path=runtime_root / "skill_env.json",
                skill_memory_path=runtime_root / "skill_memory.json",
                data_root=tmp_path / "data",
            )

    def _fake_execute_tool(*_args, **_kwargs):
        time.sleep(1.0)
        return {"ok": True}

    monkeypatch.setattr(
        mgr,
        "runtime_status",
        lambda _name: {
            "version": "1.0.0",
            "active_slot": "A",
            "resolved_manifest": str(manifest_path),
            "ready": True,
        },
    )
    monkeypatch.setattr(mgr, "_runtime_env", lambda _name: _FakeEnv())
    monkeypatch.setattr(mgr, "_persist_skill_env", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(skill_manager_module, "_admit_skill_tool_yjs_work", lambda *_args, **_kwargs: {"allowed": True})
    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    started = time.perf_counter()
    with pytest.raises(TimeoutError):
        mgr.run_tool(skill_name, "hang", {})
    elapsed = time.perf_counter() - started

    assert elapsed < 0.4


def test_prepare_runtime_keeps_patch_data_shared_without_copy(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "copy_data_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: copy_data_skill\nversion: '1.0.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.prepare_version("1.0.0")
    (env.internal_root("1.0.0") / "state.json").write_text('{"value": 1}', encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": "B",
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": {},
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )

    result = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")

    assert result.data_migration is not None
    assert result.data_migration["mode"] == "shared"
    assert result.data_migration["reason"] == "same_runtime_bucket"
    assert (env.internal_root("1.0.0") / "state.json").read_text(encoding="utf-8") == '{"value": 1}'


def test_prepare_runtime_runs_custom_internal_data_migration_tool(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "migrate_data_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (
        skill_dir / "skill.yaml"
    ).write_text(
        "name: migrate_data_skill\nversion: '1.1.0'\ndata_migration_tool: migrate_data\n",
        encoding="utf-8",
    )

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.prepare_version("1.0.0")
    (env.internal_root("1.0.0") / "old.txt").write_text("legacy", encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.1.0",
            "slot": "B",
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": {
                "migrate_data": {
                    "module": "skills.migrate_data_skill.handlers.main",
                    "callable": "migrate_data",
                }
            },
            "default_tool": "",
            "data_migration_tool": "migrate_data",
            "data_migration": {"tool": "migrate_data"},
        },
    )

    captured: dict[str, object] = {}

    def _fake_execute_tool(skill_dir_arg, *, module=None, attr=None, payload=None, extra_paths=None):
        captured["module"] = module
        captured["attr"] = attr
        captured["payload"] = dict(payload or {})
        target = Path(str(payload["target_internal_dir"]))
        target.mkdir(parents=True, exist_ok=True)
        (target / "migrated.txt").write_text("ok", encoding="utf-8")
        return {"ok": True, "migrated": True}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    result = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")

    assert result.data_migration is not None
    assert result.data_migration["mode"] == "tool"
    assert result.data_migration["tool"] == "migrate_data"
    assert captured["attr"] == "migrate_data"
    assert captured["payload"]["source_runtime_bucket"] == "v1.0"
    assert captured["payload"]["target_runtime_bucket"] == "v1.1"
    assert (env.internal_root("1.1.0") / "migrated.txt").read_text(encoding="utf-8") == "ok"


def test_prepare_runtime_copies_bucket_data_when_migration_file_missing(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "missing_migration_file_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: missing_migration_file_skill\nversion: '1.1.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.prepare_version("1.0.0")
    (env.data_root("1.0.0") / "internal" / "state.txt").write_text("old", encoding="utf-8")
    (env.data_root("1.0.0") / "files" / "blob.txt").write_text("blob", encoding="utf-8")
    (env.state_dir("1.0.0") / "session.json").write_text('{"cursor": 7}', encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))

    result = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")

    assert result.data_migration["mode"] == "copy"
    assert result.data_migration["reason"] == "data_migration_file_missing"
    assert result.data_migration["source_runtime_bucket"] == "v1.0"
    assert result.data_migration["target_runtime_bucket"] == "v1.1"
    assert (env.data_root("1.1.0") / "internal" / "state.txt").read_text(encoding="utf-8") == "old"
    assert (env.data_root("1.1.0") / "files" / "blob.txt").read_text(encoding="utf-8") == "blob"
    assert (env.state_dir("1.1.0") / "session.json").read_text(encoding="utf-8") == '{"cursor": 7}'


def test_prepare_runtime_stages_legacy_skill_state_and_archives_only_after_cutover(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "legacy_state_owner_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "def handle(payload=None):\n    return payload or {}\n",
        encoding="utf-8",
    )
    (skill_dir / "skill.yaml").write_text(
        "name: legacy_state_owner_skill\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    legacy = Path(ctx.paths.state_dir()) / "skills" / skill_name
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "cursor.json").write_text('{"cursor": 11}', encoding="utf-8")
    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))

    result = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")
    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    slot = env.build_slot_paths("1.0.0", "B")

    assert result.data_migration["legacy_state"]["phase"] == "prepare"
    assert (slot.state_dir / "cursor.json").read_text(encoding="utf-8") == '{"cursor": 11}'
    assert legacy.is_dir(), "prepare must retain state for the active legacy runtime"

    refreshed = mgr._adopt_legacy_skill_state(
        skill_name=skill_name,
        target_state_dir=slot.state_dir,
        marker_path=slot.legacy_state_adoption_marker,
        refresh=True,
    )
    archived = mgr._archive_adopted_legacy_skill_state(
        skill_name=skill_name,
        target_state_dir=slot.state_dir,
        marker_path=slot.legacy_state_adoption_marker,
    )

    assert refreshed["phase"] == "activation_refresh"
    assert archived["ok"] is True
    assert not legacy.exists()
    assert (Path(archived["archive"]) / "cursor.json").read_text(encoding="utf-8") == '{"cursor": 11}'


def test_legacy_adoption_receipt_moves_out_of_application_data() -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "legacy_receipt_owner_skill"
    legacy = Path(ctx.paths.state_dir()) / "skills" / skill_name
    legacy.mkdir(parents=True)
    (legacy / "cursor.json").write_text('{"cursor": 12}', encoding="utf-8")
    env = SkillRuntimeEnvironment(
        skills_root=Path(ctx.paths.skills_dir()),
        skill_name=skill_name,
    )
    env.prepare_version("1.0.0")
    slot = env.build_slot_paths("1.0.0", "A")
    (slot.state_dir / "cursor.json").write_text('{"cursor": 12}', encoding="utf-8")
    old_marker = slot.internal_data_dir / "legacy-state-adoption.json"
    old_marker.write_text(
        json.dumps(
            {
                "schema": "adaos.skill_state.legacy_adoption.v1",
                "skill": skill_name,
                "source": str(legacy.resolve()),
                "target": str(slot.state_dir),
                "marker": str(old_marker),
                "ok": True,
            }
        ),
        encoding="utf-8",
    )

    adopted = mgr._adopt_legacy_skill_state(
        skill_name=skill_name,
        target_state_dir=slot.state_dir,
        marker_path=slot.legacy_state_adoption_marker,
    )

    assert adopted["reason"] == "already_staged"
    assert slot.legacy_state_adoption_marker.is_file()
    assert not old_marker.exists()


def test_activate_runtime_loads_declarations_before_handlers(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "runtime_projection_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def ping(payload=None):\n    return {'ok': True}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text(
        """
name: runtime_projection_skill
version: '1.0.0'
default_tool: ping
tools:
  - name: ping
    entry: handlers.main:ping
data_projections:
  - scope: subnet
    slot: contract.snapshot
    targets:
      - backend: yjs
        path: data/contracts/snapshot
data_routes:
  - surface: modal:contract
    route: stream
    receiver: contract.events
""".lstrip(),
        encoding="utf-8",
    )
    (skill_dir / "webui.json").write_text(
        '{"webio":{"receivers":{"contract.webui":{"mode":"replace"}}}}',
        encoding="utf-8",
    )

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    def _assert_declarations_loaded(**_kwargs) -> None:
        rule = ctx.projections.resolve_rule("subnet", "contract.snapshot")
        assert rule is not None
        assert runtime_stream_receiver_patterns(skill_name) == (
            "contract.events",
            "contract.webui",
        )

    monkeypatch.setattr(mgr, "_smoke_import", _assert_declarations_loaded)
    monkeypatch.setattr(skill_manager_module, "execute_tool", lambda *args, **kwargs: {"ok": True})

    runtime = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version=runtime.version, slot=runtime.slot)

    rule = ctx.projections.resolve_rule("subnet", "contract.snapshot")

    assert rule is not None
    assert rule.targets[0].backend == "yjs"
    assert rule.targets[0].path == "data/contracts/snapshot"
    assert mgr.run_tool(skill_name, "ping", {}) == {"ok": True}
    mgr._load_runtime_declarations(skill_name, {"data_projections": []}, artifact_root=skill_dir)
    assert ctx.projections.resolve_rule("subnet", "contract.snapshot") is None


def test_prepare_runtime_runs_reserved_data_migration_file(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "reserved_migration_file_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "migrations").mkdir(parents=True, exist_ok=True)
    (skill_dir / "shared_domain").mkdir(parents=True, exist_ok=True)
    (skill_dir / "shared_domain" / "__init__.py").write_text("", encoding="utf-8")
    (skill_dir / "shared_domain" / "repository.py").write_text(
        "OWNER = 'reserved-migration-target'\n",
        encoding="utf-8",
    )
    (skill_dir / "migrations" / "data_migration.py").write_text(
        "from pathlib import Path\n"
        "from shared_domain.repository import OWNER\n"
        "def migrate(payload):\n"
        "    target = Path(payload['target_internal_dir'])\n"
        "    target.mkdir(parents=True, exist_ok=True)\n"
        "    (target / 'migrated.txt').write_text(payload['source_runtime_bucket'] + '->' + payload['target_runtime_bucket'], encoding='utf-8')\n"
        "    return {'ok': True, 'via': 'reserved-file', 'owner': OWNER}\n",
        encoding="utf-8",
    )
    (skill_dir / "skill.yaml").write_text("name: reserved_migration_file_skill\nversion: '2.1.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.prepare_version("2.0.0")
    (env.internal_root("2.0.0") / "old.txt").write_text("old", encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))

    conflicting_package = ModuleType("shared_domain")
    conflicting_package.__path__ = []
    conflicting_package.__file__ = str(skill_dir.parent / "other_skill" / "shared_domain" / "__init__.py")
    conflicting_repository = ModuleType("shared_domain.repository")
    conflicting_repository.__file__ = str(skill_dir.parent / "other_skill" / "shared_domain" / "repository.py")
    conflicting_repository.OWNER = "other-skill"
    monkeypatch.setitem(sys.modules, "shared_domain", conflicting_package)
    monkeypatch.setitem(sys.modules, "shared_domain.repository", conflicting_repository)

    result = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")

    assert result.data_migration["mode"] == "file"
    assert str(result.data_migration["tool"]).replace("\\", "/") == "migrations/data_migration.py"
    assert result.data_migration["result"]["via"] == "reserved-file"
    assert result.data_migration["result"]["owner"] == "reserved-migration-target"
    assert sys.modules["shared_domain.repository"] is conflicting_repository
    assert (env.internal_root("2.1.0") / "migrated.txt").read_text(encoding="utf-8") == "v2.0->v2.1"


def test_rollback_runtime_refuses_unprepared_previous_slot(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "internal_switch_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: internal_switch_skill\nversion: '1.0.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.prepare_version("1.0.0")
    (env.internal_root("1.0.0") / "state.json").write_text('{"value": 1}', encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": "B",
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": {},
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)
    monkeypatch.setattr(
        mgr,
        "_invoke_shutdown_hooks",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("invalid rollback must not stop the active slot")),
    )

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")
    assert (env.internal_root("1.0.0") / "state.json").exists()

    mgr.activate_runtime(skill_name, version="1.0.0", slot="B")
    assert (env.internal_root("1.0.0") / "state.json").exists()

    with pytest.raises(RuntimeError, match="no valid previous runtime selection"):
        mgr.rollback_runtime(skill_name)
    assert env.read_active_slot("1.0.0") == "B"
    assert (env.internal_root("1.0.0") / "state.json").exists()

    env.set_active_slot("1.0.0", "A")
    invalid_status = mgr.runtime_status(skill_name)
    assert invalid_status["active_selection_valid"] is False
    assert invalid_status["active_selection_reason"] == "resolved_manifest_missing"
    assert invalid_status["recoverable_slot"] == "B"


def test_patch_runtime_uses_ab_slots_and_rollback_restores_slot_version(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "patch_bucket_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: patch_bucket_skill\nversion: '0.1.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))

    def _enrich(**kwargs):
        version = str(kwargs["manifest"].get("version") or "0.0.0")
        return {
            "name": skill_name,
            "version": version,
            "runtime_bucket": kwargs["slot"].root.parent.parent.name,
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": {},
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        }

    monkeypatch.setattr(mgr, "_enrich_manifest", _enrich)
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    initial = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version=initial.version, slot=initial.slot)

    (skill_dir / "skill.yaml").write_text("name: patch_bucket_skill\nversion: '0.1.1'\n", encoding="utf-8")
    patch = mgr.prepare_runtime(skill_name, run_tests=False)

    assert patch.slot == "B"
    assert env.version_root("0.1.0") == env.version_root("0.1.1")

    mgr.activate_runtime(skill_name, version=patch.version, slot=patch.slot)
    assert env.resolve_active_version() == "0.1.1"
    assert env.read_active_slot("0.1.1") == "B"

    restored = mgr.rollback_runtime(skill_name)

    assert restored == "A"
    assert env.resolve_active_version() == "0.1.0"
    assert mgr.runtime_status(skill_name)["version"] == "0.1.0"


def test_rollback_rejects_quarantined_previous_slot_without_blocking_active_slot(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "quarantined_rollback_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "def handle(payload=None):\n    return payload or {}\n",
        encoding="utf-8",
    )
    (skill_dir / "skill.yaml").write_text(
        "name: quarantined_rollback_skill\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
            },
            "tools": {},
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    first = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version=first.version, slot="A")
    mgr.deactivate_runtime(
        skill_name,
        reason="runtime_migration_failed",
        failure_kind="migration",
        failed_stage="tests",
        source="test",
    )
    second = mgr.prepare_runtime(
        skill_name,
        run_tests=False,
        preferred_slot="B",
        allow_deactivated=True,
    )
    mgr.activate_runtime(skill_name, version=second.version, slot="B")

    status = mgr.runtime_status(skill_name)
    assert status["active_slot"] == "B"
    assert status["active"] is True
    assert status["deactivated"] is False
    assert status["deactivation_applies_to_active"] is False
    assert status["recoverable_slot"] is None
    assert status["deactivation"] == {}
    assert env.read_version_metadata("1.0.0")["slots"]["A"]["quarantine"]["quarantined"] is True

    with pytest.raises(RuntimeError, match="quarantined_runtime"):
        mgr.rollback_runtime(skill_name)
    assert env.read_active_slot("1.0.0") == "B"


def test_minor_runtime_migrates_bucket_data_and_rollback_restores_previous_bucket(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "minor_bucket_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: minor_bucket_skill\nversion: '1.0.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))

    def _enrich(**kwargs):
        version = str(kwargs["manifest"].get("version") or "0.0.0")
        tools = {}
        data_migration_tool = ""
        data_migration = {}
        if version == "1.1.0":
            tools["migrate_data"] = {
                "module": "skills.minor_bucket_skill.handlers.main",
                "callable": "migrate_data",
            }
            data_migration_tool = "migrate_data"
            data_migration = {"tool": "migrate_data"}
        return {
            "name": skill_name,
            "version": version,
            "runtime_bucket": kwargs["slot"].root.parent.parent.name,
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": tools,
            "default_tool": "",
            "data_migration_tool": data_migration_tool,
            "data_migration": data_migration,
        }

    monkeypatch.setattr(mgr, "_enrich_manifest", _enrich)
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    def _fake_execute_tool(skill_dir_arg, *, module=None, attr=None, payload=None, extra_paths=None):
        target = Path(str(payload["target_internal_dir"]))
        target.mkdir(parents=True, exist_ok=True)
        (target / "migrated.txt").write_text("v1.1", encoding="utf-8")
        return {"ok": True}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    initial = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version=initial.version, slot=initial.slot)
    (env.internal_root("1.0.0") / "state.txt").write_text("v1.0", encoding="utf-8")

    (skill_dir / "skill.yaml").write_text(
        "name: minor_bucket_skill\nversion: '1.1.0'\ndata_migration_tool: migrate_data\n",
        encoding="utf-8",
    )
    migrated = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")

    assert migrated.data_migration is not None
    assert migrated.data_migration["mode"] == "tool"
    assert env.version_root("1.0.0") != env.version_root("1.1.0")
    assert (env.internal_root("1.1.0") / "migrated.txt").read_text(encoding="utf-8") == "v1.1"

    mgr.activate_runtime(skill_name, version=migrated.version, slot=migrated.slot)
    assert env.resolve_active_version() == "1.1.0"
    assert env.data_root() == env.data_root("1.1.0")

    restored = mgr.rollback_runtime(skill_name)

    assert restored == "A"
    assert env.resolve_active_version() == "1.0.0"
    assert env.data_root() == env.data_root("1.0.0")
    assert (env.internal_root() / "state.txt").read_text(encoding="utf-8") == "v1.0"


def test_runtime_tree_cleanup_preserves_linked_state_and_removes_dangling_aliases(tmp_path) -> None:
    retained = tmp_path / "retained"
    retained.mkdir()
    marker = retained / "user-data.txt"
    marker.write_text("keep", encoding="utf-8")
    obsolete = tmp_path / "obsolete"
    obsolete.mkdir()
    try:
        (obsolete / "linked-state").symlink_to(retained, target_is_directory=True)
        (obsolete / "dangling-slot").symlink_to(tmp_path / "absent", target_is_directory=True)
    except OSError:
        if os.name == "nt":
            pytest.skip("This Windows account cannot create symbolic links")
        raise
    manager = SkillManager(git=SimpleNamespace(), paths=SimpleNamespace(), caps=_Caps())
    manager._remove_tree(obsolete)
    assert marker.read_text(encoding="utf-8") == "keep"
    assert not obsolete.exists()


def test_activate_runtime_prunes_older_buckets_beyond_previous(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "prune_history_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: prune_history_skill\nversion: '1.0.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": str(kwargs["manifest"].get("version") or "0.0.0"),
            "runtime_bucket": kwargs["slot"].root.parent.parent.name,
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": {},
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    first = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version=first.version, slot=first.slot)

    (skill_dir / "skill.yaml").write_text("name: prune_history_skill\nversion: '1.1.0'\n", encoding="utf-8")
    second = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")
    mgr.activate_runtime(skill_name, version=second.version, slot=second.slot)

    (skill_dir / "skill.yaml").write_text("name: prune_history_skill\nversion: '1.2.0'\n", encoding="utf-8")
    third = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version=third.version, slot=third.slot)

    assert env.version_root("1.2.0").exists()
    assert env.version_root("1.1.0").exists()
    assert not env.version_root("1.0.0").exists()


def test_deactivate_runtime_blocks_execution_until_reactivated(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "deactivate_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: deactivate_skill\nversion: '1.0.0'\n", encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": {"handle": {"module": "skills.deactivate_skill.handlers.main", "callable": "handle"}},
            "default_tool": "handle",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)
    monkeypatch.setattr(skill_manager_module, "execute_tool", lambda *args, **kwargs: {"ok": True})

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version="1.0.0", slot="A")

    payload = mgr.deactivate_runtime(skill_name, reason="post_commit_check_failed")
    status = mgr.runtime_status(skill_name)

    assert payload["deactivated"] is True
    assert status["deactivated"] is True
    assert status["active"] is False
    assert status["deactivation"]["reason"] == "post_commit_check_failed"

    try:
        mgr.run_tool(skill_name, None, {})
    except RuntimeError as exc:
        assert "deactivated" in str(exc)
    else:  # pragma: no cover - regression guard
        raise AssertionError("expected deactivated skill execution to fail")

    mgr.activate_runtime(skill_name, version="1.0.0", slot="A")
    status_after = mgr.runtime_status(skill_name)
    assert status_after["deactivated"] is False
    assert status_after["active"] is True


def test_prepare_runtime_skips_deactivated_skill_before_dependency_install(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "deactivated_prepare_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text(
        "name: deactivated_prepare_skill\nversion: '1.0.0'\ndependencies:\n  - torch>=2.2.0\n",
        encoding="utf-8",
    )
    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.deactivation_marker().parent.mkdir(parents=True, exist_ok=True)
    env.write_deactivation(
        {
            "deactivated": True,
            "reason": "post_commit_checks_failed",
            "version": "1.0.0",
        }
    )

    def _should_not_prepare(**_kwargs):
        raise AssertionError("dependency preparation must not run for deactivated skills")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", _should_not_prepare)

    with pytest.raises(RuntimeError, match="deactivated"):
        mgr.prepare_runtime(skill_name, run_tests=False)

    (skill_dir / "skill.yaml").write_text(
        "name: deactivated_prepare_skill\nversion: '1.0.1'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        mgr,
        "_prepare_runtime_environment",
        lambda **_kwargs: (Path("python"), []),
    )
    recovered = mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    assert recovered.version == "1.0.1"
    assert env.read_deactivation()["deactivated"] is True


def test_activate_runtime_reprepares_same_version_after_project_removal(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "project_reinstall_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "def handle(payload=None):\n    return payload or {}\n", encoding="utf-8"
    )
    (skill_dir / "skill.yaml").write_text(
        "name: project_reinstall_skill\nversion: '1.0.0'\n", encoding="utf-8"
    )

    monkeypatch.setattr(
        mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), [])
    )
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
            },
            "tools": {
                "handle": {
                    "module": "skills.project_reinstall_skill.handlers.main",
                    "callable": "handle",
                }
            },
            "default_tool": "handle",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(
        skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    initial = mgr.prepare_runtime(
        skill_name,
        run_tests=False,
        preferred_slot="A",
        source_manifest_digest="sha256:" + "a" * 64,
        package_digest="sha256:" + "1" * 64,
        package_manifest_digest="sha256:" + "2" * 64,
    )
    mgr.activate_runtime(
        skill_name,
        version=initial.version,
        slot=initial.slot,
        source_manifest_digest="sha256:" + "a" * 64,
        package_digest="sha256:" + "1" * 64,
        package_manifest_digest="sha256:" + "2" * 64,
    )
    mgr.deactivate_runtime(
        skill_name,
        reason="project_deployment_removed",
        source="project_deployment",
        status="removed",
        transient=False,
    )

    with pytest.raises(RuntimeError, match='exact_runtime_candidate_not_prepared'):
        mgr.activate_runtime(skill_name, version='1.0.0',
            source_manifest_digest='sha256:' + 'b' * 64,
            package_digest='sha256:' + '3' * 64, package_manifest_digest='sha256:' + '4' * 64)
    mgr.prepare_runtime(skill_name, preferred_slot='B', allow_deactivated=True,
        source_manifest_digest='sha256:' + 'b' * 64,
        package_digest='sha256:' + '3' * 64, package_manifest_digest='sha256:' + '4' * 64)
    selected = mgr.activate_runtime(
        skill_name,
        version="1.0.0",
        source_manifest_digest="sha256:" + "b" * 64,
        package_digest="sha256:" + "3" * 64,
        package_manifest_digest="sha256:" + "4" * 64,
    )

    assert selected == "B"
    status = mgr.runtime_status(skill_name)
    assert status["deactivated"] is False
    assert mgr.active_runtime_source_manifest_digest(skill_name) == "sha256:" + "b" * 64
    assert mgr.active_runtime_package_identity(skill_name) == {
        "version": "1.0.0",
        "slot": "B",
        "package_digest": "sha256:" + "3" * 64,
        "package_manifest_digest": "sha256:" + "4" * 64,
        "source_manifest_digest": "sha256:" + "b" * 64,
    }


def test_active_runtime_adopts_legacy_provenance_only_from_exact_slot_bytes(
    monkeypatch,
) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "legacy_provenance_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "def handle(payload=None):\n    return payload or {}\n",
        encoding="utf-8",
    )
    (skill_dir / "skill.yaml").write_text(
        "name: legacy_provenance_skill\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    source_ref = ArtifactSourceRef(
        forge="test",
        repository="tests/runtime-provenance",
        revision="sha256:" + "a" * 64,
        path_scope=(f"skills/{skill_name}/",),
    )
    monkeypatch.setattr(
        mgr,
        "_prepare_runtime_environment",
        lambda **kwargs: (Path("python"), []),
    )
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)
    monkeypatch.setattr(
        skill_manager_module,
        "install_skill_in_capacity",
        lambda *args, **kwargs: None,
    )

    prepared = mgr.prepare_runtime(
        skill_name,
        run_tests=False,
        preferred_slot="A",
    )
    mgr.activate_runtime(
        skill_name,
        version=prepared.version,
        slot=prepared.slot,
    )
    assert mgr.active_runtime_package_identity(skill_name)["package_digest"] is None
    active_root = (
        SkillRuntimeEnvironment(
            skills_root=Path(ctx.paths.skills_dir()),
            skill_name=skill_name,
        ).build_slot_paths("1.0.0", "A").src_dir
        / "skills"
        / skill_name
    )
    expected = build_artifact_package(
        active_root,
        kind="skill",
        source_ref=source_ref,
    ).ref

    receipt = mgr.adopt_active_runtime_package_identity(
        skill_name,
        package=expected.to_dict(),
    )

    assert receipt["adopted"] is True
    assert mgr.active_runtime_package_identity(skill_name) == {
        "version": "1.0.0",
        "slot": "A",
        "package_digest": expected.digest,
        "package_manifest_digest": expected.manifest_digest,
        "source_manifest_digest": receipt["source_manifest_digest"],
    }


def test_active_runtime_provenance_adoption_rejects_drifted_slot_bytes(
    monkeypatch,
) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "drifted_provenance_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "def handle(payload=None):\n    return payload or {}\n",
        encoding="utf-8",
    )
    (skill_dir / "skill.yaml").write_text(
        "name: drifted_provenance_skill\nversion: '1.0.0'\n",
        encoding="utf-8",
    )
    source_ref = ArtifactSourceRef(
        forge="test",
        repository="tests/runtime-provenance",
        revision="sha256:" + "b" * 64,
        path_scope=(f"skills/{skill_name}/",),
    )
    monkeypatch.setattr(
        mgr,
        "_prepare_runtime_environment",
        lambda **kwargs: (Path("python"), []),
    )
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)
    monkeypatch.setattr(
        skill_manager_module,
        "install_skill_in_capacity",
        lambda *args, **kwargs: None,
    )
    prepared = mgr.prepare_runtime(
        skill_name,
        run_tests=False,
        preferred_slot="A",
    )
    mgr.activate_runtime(
        skill_name,
        version=prepared.version,
        slot=prepared.slot,
    )
    active_root = (
        SkillRuntimeEnvironment(
            skills_root=Path(ctx.paths.skills_dir()),
            skill_name=skill_name,
        ).build_slot_paths("1.0.0", "A").src_dir
        / "skills"
        / skill_name
    )
    expected = build_artifact_package(
        active_root,
        kind="skill",
        source_ref=source_ref,
    ).ref
    active_source = active_root / "handlers" / "main.py"
    active_source.write_text(
        "def handle(payload=None):\n    return {'drifted': True}\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="bytes do not match"):
        mgr.adopt_active_runtime_package_identity(
            skill_name,
            package=expected.to_dict(),
        )


def test_activate_runtime_does_not_switch_slot_before_smoke_import(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "atomic_activate_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: atomic_activate_skill\nversion: '1.0.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {"skill_env": str(kwargs["slot"].skill_env_path), "skill_memory": str(kwargs["slot"].skill_memory_path)},
            "tools": {"handle": {"module": "skills.atomic_activate_skill.handlers.main", "callable": "handle"}},
            "default_tool": "handle",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")
    assert env.read_active_slot("1.0.0") == "A"

    monkeypatch.setattr(
        mgr,
        "_smoke_import",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("broken handler import")),
    )

    try:
        mgr.activate_runtime(skill_name, version="1.0.0", slot="B")
    except RuntimeError as exc:
        assert "broken handler import" in str(exc)
    else:  # pragma: no cover - regression guard
        raise AssertionError("expected activation to fail")

    assert env.read_active_slot("1.0.0") == "A"


def test_activate_runtime_runs_lifecycle_hooks_and_publishes_status(monkeypatch) -> None:
    ctx = get_ctx()
    ctx.config = SimpleNamespace(
        node_id_value="node-lifecycle",
        subnet_id_value="subnet-lifecycle",
        role="hub",
    )
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "lifecycle_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: lifecycle_skill\nversion: '1.0.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.prepare_version("1.0.0")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
                "python_paths": [],
            },
            "tools": {
                "persist_state": {"module": "skills.lifecycle_skill.handlers.main", "callable": "persist_state"},
                "dispose_tool": {"module": "skills.lifecycle_skill.handlers.main", "callable": "dispose_tool"},
                "after_activate_tool": {"module": "skills.lifecycle_skill.handlers.main", "callable": "after_activate_tool"},
                "rehydrate_tool": {"module": "skills.lifecycle_skill.handlers.main", "callable": "rehydrate_tool"},
            },
            "lifecycle": {
                "persist_before_switch": "persist_state",
                "dispose": "dispose_tool",
                "after_activate": "after_activate_tool",
                "rehydrate": "rehydrate_tool",
            },
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    calls: list[tuple[str | None, dict[str, object]]] = []
    owner_bindings: list[tuple[str | None, str | None, str | None]] = []

    def _fake_execute_tool(skill_dir_arg, *, module=None, attr=None, payload=None, extra_paths=None):
        calls.append((attr, dict(payload or {})))
        owner_bindings.append(
            (
                os.environ.get("ADAOS_NODE_ID"),
                os.environ.get("ADAOS_SUBNET_ID"),
                os.environ.get("ADAOS_NODE_ROLE"),
            )
        )
        return {"ok": True, "attr": attr}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="B")
    mgr.activate_runtime(skill_name, version="1.0.0", slot="B")

    status = mgr.runtime_status(skill_name)

    assert [name for name, _payload in calls] == [
        "persist_state",
        "dispose_tool",
        "after_activate_tool",
        "rehydrate_tool",
    ]
    assert calls[1][1]["reason"] == "runtime_slot_switch"
    assert calls[1][1]["target_slot"] == "B"
    assert owner_bindings == [
        ("node-lifecycle", "subnet-lifecycle", "hub"),
    ] * 4
    assert status["lifecycle"]["persist"]["ok"] is True
    assert status["lifecycle"]["persist"]["skipped"] is False
    assert status["lifecycle"]["after_activate"]["tool"] == "after_activate_tool"
    assert status["lifecycle"]["rehydrate"]["tool"] == "rehydrate_tool"
    assert status["lifecycle"]["healthcheck"]["ok"] is True


def test_deactivate_runtime_runs_before_deactivate_hook(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "before_deactivate_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: before_deactivate_skill\nversion: '1.0.0'\n", encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
                "python_paths": [],
            },
            "tools": {
                "before_deactivate_tool": {
                    "module": "skills.before_deactivate_skill.handlers.main",
                    "callable": "before_deactivate_tool",
                }
            },
            "lifecycle": {"before_deactivate": "before_deactivate_tool"},
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    calls: list[tuple[str | None, dict[str, object]]] = []

    def _fake_execute_tool(skill_dir_arg, *, module=None, attr=None, payload=None, extra_paths=None):
        calls.append((attr, dict(payload or {})))
        return {"ok": True, "attr": attr}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version="1.0.0", slot="A")
    payload = mgr.deactivate_runtime(skill_name, reason="manual_check")
    status = mgr.runtime_status(skill_name)

    assert payload["deactivated"] is True
    assert [name for name, _payload in calls] == ["before_deactivate_tool"]
    assert status["lifecycle"]["before_deactivate"]["tool"] == "before_deactivate_tool"


def test_deactivate_runtime_runs_shutdown_hooks_in_order(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "shutdown_hooks_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: shutdown_hooks_skill\nversion: '1.0.0'\n", encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
                "python_paths": [],
            },
            "tools": {
                "drain_tool": {"module": "skills.shutdown_hooks_skill.handlers.main", "callable": "drain_tool"},
                "dispose_tool": {"module": "skills.shutdown_hooks_skill.handlers.main", "callable": "dispose_tool"},
                "before_deactivate_tool": {
                    "module": "skills.shutdown_hooks_skill.handlers.main",
                    "callable": "before_deactivate_tool",
                },
            },
            "lifecycle": {
                "drain": "drain_tool",
                "dispose": "dispose_tool",
                "before_deactivate": "before_deactivate_tool",
            },
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    calls: list[str | None] = []

    def _fake_execute_tool(skill_dir_arg, *, module=None, attr=None, payload=None, extra_paths=None):
        calls.append(attr)
        return {"ok": True, "attr": attr}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version="1.0.0", slot="A")
    status = mgr.runtime_status(skill_name)
    assert status["lifecycle"]["drain"]["skipped"] is True

    mgr.deactivate_runtime(skill_name, reason="manual_check")
    status = mgr.runtime_status(skill_name)

    assert calls == ["drain_tool", "dispose_tool", "before_deactivate_tool"]
    assert status["lifecycle"]["drain"]["tool"] == "drain_tool"
    assert status["lifecycle"]["dispose"]["tool"] == "dispose_tool"
    assert status["lifecycle"]["before_deactivate"]["tool"] == "before_deactivate_tool"


def test_failed_rehydrate_restores_previous_active_version(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "rehydrate_restore_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: rehydrate_restore_skill\nversion: '2.0.0'\n", encoding="utf-8")

    env = SkillRuntimeEnvironment(skills_root=Path(ctx.paths.skills_dir()), skill_name=skill_name)
    env.prepare_version("1.0.0")
    env.prepare_version("2.0.0")
    env.active_version_marker().write_text("1.0.0", encoding="utf-8")
    env.set_active_slot("1.0.0", "A")
    env.record_active_selection("1.0.0", "A")

    def _fake_enrich_manifest(**kwargs):
        version = kwargs["slot"].version
        return {
            "name": skill_name,
            "version": version,
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
                "python_paths": [],
            },
            "tools": {
                "rehydrate_tool": {"module": "skills.rehydrate_restore_skill.handlers.main", "callable": "rehydrate_tool"},
                "drain_tool": {"module": "skills.rehydrate_restore_skill.handlers.main", "callable": "drain_tool"},
                "dispose_tool": {"module": "skills.rehydrate_restore_skill.handlers.main", "callable": "dispose_tool"},
                "before_deactivate_tool": {
                    "module": "skills.rehydrate_restore_skill.handlers.main",
                    "callable": "before_deactivate_tool",
                },
            },
            "lifecycle": {
                "rehydrate": "rehydrate_tool",
                "drain": "drain_tool",
                "dispose": "dispose_tool",
                "before_deactivate": "before_deactivate_tool",
            },
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        }

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(mgr, "_enrich_manifest", _fake_enrich_manifest)
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    calls: list[str | None] = []

    def _fake_execute_tool(skill_dir_arg, *, module=None, attr=None, payload=None, extra_paths=None):
        calls.append(attr)
        if attr == "rehydrate_tool" and payload.get("version") == "2.0.0":
            raise RuntimeError("rehydrate exploded")
        return {"ok": True, "attr": attr}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    mgr.prepare_runtime(skill_name, version_override="1.0.0", run_tests=False, preferred_slot="A")
    mgr.prepare_runtime(skill_name, version_override="2.0.0", run_tests=False, preferred_slot="B")

    try:
        mgr.activate_runtime(skill_name, version="2.0.0", slot="B")
    except RuntimeError as exc:
        assert "activation rehydrate failed" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected activation failure")

    assert env.resolve_active_version() == "1.0.0"
    assert env.read_active_slot("1.0.0") == "A"
    status = mgr.runtime_status(skill_name)
    assert status["version"] == "1.0.0"

    failed_meta = env.read_version_metadata("2.0.0")
    failed_lifecycle = failed_meta["slots"]["B"]["lifecycle"]
    assert failed_lifecycle["healthcheck"]["ok"] is False
    assert failed_lifecycle["rollback"]["ok"] is True
    assert failed_lifecycle["rollback"]["restored_active_version"] == "1.0.0"
    assert failed_lifecycle["rollback"]["rehydrate"]["ok"] is True
    assert calls == [
        "dispose_tool",
        "rehydrate_tool",
        "drain_tool",
        "dispose_tool",
        "before_deactivate_tool",
        "rehydrate_tool",
    ]


def test_shutdown_active_runtimes_runs_requested_hook_subset(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps(), registry=SimpleNamespace(list=lambda: [SimpleNamespace(name="shutdown_subset_skill", installed=True)]))
    skill_name = "shutdown_subset_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: shutdown_subset_skill\nversion: '1.0.0'\n", encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
                "python_paths": [],
            },
            "tools": {
                "drain_tool": {"module": "skills.shutdown_subset_skill.handlers.main", "callable": "drain_tool"},
                "dispose_tool": {"module": "skills.shutdown_subset_skill.handlers.main", "callable": "dispose_tool"},
                "before_deactivate_tool": {
                    "module": "skills.shutdown_subset_skill.handlers.main",
                    "callable": "before_deactivate_tool",
                },
            },
            "lifecycle": {
                "drain": "drain_tool",
                "dispose": "dispose_tool",
                "before_deactivate": "before_deactivate_tool",
            },
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    calls: list[str | None] = []

    def _fake_execute_tool(skill_dir_arg, *, module=None, attr=None, payload=None, extra_paths=None):
        calls.append(attr)
        return {"ok": True, "attr": attr}

    monkeypatch.setattr(skill_manager_module, "execute_tool", _fake_execute_tool)

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version="1.0.0", slot="A")

    report = mgr.shutdown_active_runtimes(reason="drain_for_update", event_type="subnet.draining", hooks=("drain",))
    status = mgr.runtime_status(skill_name)

    assert report["ok"] is True
    assert report["active_total"] == 1
    assert calls == ["drain_tool"]
    assert status["lifecycle"]["drain"]["tool"] == "drain_tool"
    assert status["lifecycle"]["dispose"]["skipped"] is True


def test_process_lifecycle_hooks_target_only_the_active_runtime(monkeypatch, tmp_path) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    manifest_path = tmp_path / "resolved.json"
    metadata = {"slots": {"B": {"lifecycle": {}}}}
    writes: list[tuple[str, dict]] = []
    calls: list[tuple[str, dict]] = []

    env = SimpleNamespace(
        build_slot_paths=lambda version, slot: SimpleNamespace(
            slot=slot,
            resolved_manifest=manifest_path,
        ),
        read_version_metadata=lambda version: metadata,
        write_version_metadata=lambda version, payload: writes.append((version, payload)),
    )
    monkeypatch.setattr(
        mgr,
        "runtime_status",
        lambda name: {"version": "2.0.0", "active_slot": "B", "deactivated": False},
    )
    monkeypatch.setattr(mgr, "_runtime_env", lambda name: env)
    monkeypatch.setattr(mgr, "_read_json_dict", lambda path: {"name": "process_lifecycle_skill"})

    def _invoke(**kwargs):
        calls.append((kwargs["hook_key"], dict(kwargs["payload"])))
        return {"ok": True, "skipped": False, "hook": kwargs["hook_key"]}

    monkeypatch.setattr(mgr, "_invoke_slot_lifecycle_hook", _invoke)

    disposed = mgr.dispose_runtime_process_resources(
        "process_lifecycle_skill",
        reason="worker_exit",
        event_type="skill.runtime.worker_exit",
    )
    rehydrated = mgr.rehydrate_active_runtime(
        "process_lifecycle_skill",
        reason="owner_finalize",
        event_type="skill.runtime.owner_finalize",
    )

    assert disposed["ok"] is True
    assert rehydrated["ok"] is True
    assert [hook for hook, _payload in calls] == ["dispose", "rehydrate"]
    assert calls[0][1]["state"] == "disposing_process_resources"
    assert calls[1][1]["state"] == "rehydrating_owner_resources"
    assert all(payload["version"] == "2.0.0" for _hook, payload in calls)
    assert all(payload["slot"] == "B" for _hook, payload in calls)
    assert [version for version, _payload in writes] == ["2.0.0", "2.0.0"]
    assert metadata["slots"]["B"]["lifecycle"]["dispose"]["ok"] is True
    assert metadata["slots"]["B"]["lifecycle"]["rehydrate"]["ok"] is True


def test_deactivate_runtime_persists_committed_switch_metadata(monkeypatch) -> None:
    ctx = get_ctx()
    mgr = SkillManager(git=ctx.git, paths=ctx.paths, caps=_Caps())
    skill_name = "deactivation_metadata_skill"
    skill_dir = Path(ctx.paths.skills_dir()) / skill_name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "main.py").write_text("def handle(payload=None):\n    return payload or {}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text("name: deactivation_metadata_skill\nversion: '1.0.0'\n", encoding="utf-8")

    monkeypatch.setattr(mgr, "_prepare_runtime_environment", lambda **kwargs: (Path("python"), []))
    monkeypatch.setattr(
        mgr,
        "_enrich_manifest",
        lambda **kwargs: {
            "name": skill_name,
            "version": "1.0.0",
            "slot": kwargs["slot"].slot,
            "source": str(kwargs["skill_dir"]),
            "runtime": {
                "skill_env": str(kwargs["slot"].skill_env_path),
                "skill_memory": str(kwargs["slot"].skill_memory_path),
                "python_paths": [],
            },
            "tools": {},
            "default_tool": "",
            "data_migration_tool": "",
            "data_migration": {},
        },
    )
    monkeypatch.setattr(skill_manager_module, "install_skill_in_capacity", lambda *args, **kwargs: None)
    monkeypatch.setattr(mgr, "_smoke_import", lambda **kwargs: None)

    mgr.prepare_runtime(skill_name, run_tests=False, preferred_slot="A")
    mgr.activate_runtime(skill_name, version="1.0.0", slot="A")

    payload = mgr.deactivate_runtime(
        skill_name,
        reason="post_commit_checks_failed",
        failure_kind="lifecycle",
        failed_stage="rehydrate",
        source="post_commit_check_installed_skills",
        committed_core_switch=True,
    )
    status = mgr.runtime_status(skill_name)

    assert payload["failure_kind"] == "lifecycle"
    assert payload["failed_stage"] == "rehydrate"
    assert payload["source"] == "post_commit_check_installed_skills"
    assert payload["committed_core_switch"] is True
    assert status["deactivation"]["failure_kind"] == "lifecycle"
    assert status["deactivation"]["failed_stage"] == "rehydrate"
    assert status["deactivation"]["source"] == "post_commit_check_installed_skills"
    assert status["deactivation"]["committed_core_switch"] is True
