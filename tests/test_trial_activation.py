from __future__ import annotations

from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
import yaml

from adaos.domain.artifact_release import (
    ArtifactPackageRef,
    ArtifactSourceRef,
    DependencyBinding,
    WorkspaceLock,
    WorkspaceSlot,
)
from adaos.services.artifact_pipeline.trial_activation import (
    TRIAL_WORKSPACE_LAYOUT_SCHEMA,
    TrialActivationError,
    TrialWorkspaceLayout,
    contract_preserving_shared_skill_rebindings,
    ensure_trial_workspace_shape,
    legacy_runtime_trial_root,
    legacy_runtime_trial_workspace,
    legacy_cbs_shared_skill_rebindings,
    legacy_workspace_trial_root,
    shared_skill_conflicts,
    trial_workspace_root,
    unresolved_shared_skill_conflicts,
)


def _skill(digest_char: str) -> ArtifactPackageRef:
    return ArtifactPackageRef(
        kind="skill",
        artifact_id="shared_skill",
        version="1.0.0" if digest_char == "a" else "2.0.0",
        digest="sha256:" + digest_char * 64,
        manifest_digest="sha256:" + "c" * 64,
        source_ref=ArtifactSourceRef(
            forge="github",
            repository="inimatic/adaos-registry",
            revision="d" * 40,
            path_scope=("skills/shared_skill/",),
        ),
    )


def test_runtime_trial_rejects_changed_skill_used_by_another_active_scenario() -> None:
    active = _skill("a")
    candidate = _skill("b")
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-08-06T00:00:00+00:00",
        components=(active,),
        bindings=(
            DependencyBinding(
                consumer="scenario:other",
                dependency=active.key,
                package_digest=active.digest,
            ),
        ),
    )

    conflicts = shared_skill_conflicts(
        SimpleNamespace(packages=(candidate,)),
        lock,
    )

    assert conflicts == [
        {
            "skill": "skill:shared_skill",
            "active_digest": active.digest,
            "candidate_digest": candidate.digest,
            "active_consumers": ["scenario:other"],
            "reason": "shared_skill_version_conflict",
        }
    ]


def test_runtime_trial_allows_same_skill_digest_or_closed_candidate_consumer() -> None:
    active = _skill("a")
    candidate = replace(active, version="1.0.1")
    same_digest_lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-08-06T00:00:00+00:00",
        components=(active,),
        bindings=(
            DependencyBinding(
                consumer="scenario:recipes",
                dependency=active.key,
                package_digest=active.digest,
            ),
        ),
    )
    assert not shared_skill_conflicts(
        SimpleNamespace(packages=(candidate,)),
        same_digest_lock,
    )

    changed = _skill("b")
    scenario = SimpleNamespace(key="scenario:recipes", kind="scenario")
    assert not shared_skill_conflicts(
        SimpleNamespace(packages=(changed, scenario)),
        same_digest_lock,
    )


def test_project_upgrade_allows_owned_consumer_retired_by_exact_active_release() -> None:
    active = _skill("a")
    candidate = _skill("b")
    retired_scenario = ArtifactPackageRef(
        kind="scenario",
        artifact_id="legacy_prompt",
        version="1.0.0",
        digest="sha256:" + "e" * 64,
        manifest_digest="sha256:" + "f" * 64,
        source_ref=active.source_ref,
    )
    active_release_digest = "sha256:" + "9" * 64
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-08-06T00:00:00+00:00",
        slots=(
            WorkspaceSlot(
                slot_id="builder",
                project_id="builder",
                release="builder@1.0.0",
                release_digest=active_release_digest,
            ),
        ),
        components=(active, retired_scenario),
        bindings=(
            DependencyBinding(
                consumer=retired_scenario.key,
                dependency=active.key,
                package_digest=active.digest,
            ),
        ),
    )
    plan = SimpleNamespace(
        packages=(candidate,),
        release=SimpleNamespace(project_id="builder"),
    )
    replaced_release = SimpleNamespace(
        project_id="builder",
        release_digest=active_release_digest,
        components=(active, retired_scenario),
    )

    assert not shared_skill_conflicts(
        plan,
        lock,
        replaced_release=replaced_release,
    )

    wrong_release = SimpleNamespace(
        project_id="builder",
        release_digest="sha256:" + "8" * 64,
        components=(active, retired_scenario),
    )
    assert shared_skill_conflicts(
        plan,
        lock,
        replaced_release=wrong_release,
    )[0]["active_consumers"] == [retired_scenario.key]


def test_contract_preserving_delivery_rebinds_external_consumers() -> None:
    active = _skill("a")
    candidate = _skill("b")
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-08-06T00:00:00+00:00",
        components=(active,),
        bindings=(
            DependencyBinding(
                consumer="scenario:other",
                dependency=active.key,
                package_digest=active.digest,
            ),
        ),
    )

    class _Delivery:
        binding_definition_ref = "binding-definition:shared.v1"
        binding_definition_digest = "sha256:" + "d" * 64

        @staticmethod
        def to_dict():
            return {
                "logical_entrypoint": "shared.v1",
                "physical_member": "handlers/main.py",
            }

    class _Store:
        @staticmethod
        def read_verified(digest):
            package = active if digest == active.digest else candidate
            return b"archive", SimpleNamespace(
                ref=package,
                package_manifest={
                    "files": [
                        {
                            "path": "contracts/capability.contract.json",
                            "digest": "sha256:" + "1" * 64,
                        },
                        {
                            "path": "contracts/binding.definition.json",
                            "digest": "sha256:" + "2" * 64,
                        },
                    ]
                },
                binding_deliveries=(_Delivery(),),
            )

    plan = SimpleNamespace(packages=(candidate,))
    evidence = contract_preserving_shared_skill_rebindings(plan, lock, _Store())
    unresolved, admitted = unresolved_shared_skill_conflicts(plan, lock, _Store())

    assert unresolved == []
    assert admitted == evidence
    assert evidence[0]["skill_ref"] == "skill:shared_skill"
    assert evidence[0]["active_consumers"] == ["scenario:other"]
    assert evidence[0]["status"] == "admissible"
    assert evidence[0]["evidence_digest"].startswith("sha256:")


def test_contract_change_keeps_shared_skill_conflict_fail_closed() -> None:
    active = _skill("a")
    candidate = _skill("b")
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-08-06T00:00:00+00:00",
        components=(active,),
        bindings=(
            DependencyBinding(
                consumer="scenario:other",
                dependency=active.key,
                package_digest=active.digest,
            ),
        ),
    )

    class _Delivery:
        binding_definition_ref = "binding-definition:shared.v1"
        binding_definition_digest = "sha256:" + "d" * 64

        @staticmethod
        def to_dict():
            return {
                "logical_entrypoint": "shared.v1",
                "physical_member": "handlers/main.py",
            }

    class _Store:
        @staticmethod
        def read_verified(digest):
            package = active if digest == active.digest else candidate
            capability_digest = (
                "sha256:" + ("1" if package is active else "9") * 64
            )
            return b"archive", SimpleNamespace(
                ref=package,
                package_manifest={
                    "files": [
                        {
                            "path": "contracts/capability.contract.json",
                            "digest": capability_digest,
                        },
                        {
                            "path": "contracts/binding.definition.json",
                            "digest": "sha256:" + "2" * 64,
                        },
                    ]
                },
                binding_deliveries=(_Delivery(),),
            )

    unresolved, admitted = unresolved_shared_skill_conflicts(
        SimpleNamespace(packages=(candidate,)), lock, _Store()
    )

    assert admitted == []
    assert unresolved[0]["reason"] == "shared_skill_version_conflict"


def test_explicit_legacy_digest_and_preserved_tool_abi_bridge_into_cbs() -> None:
    active = _skill("a")
    candidate = _skill("b")
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-08-06T00:00:00+00:00",
        components=(active,),
        bindings=(
            DependencyBinding(
                consumer="scenario:other",
                dependency=active.key,
                package_digest=active.digest,
            ),
        ),
    )
    active_tool = {
        "name": "run",
        "input_schema": {"type": "object"},
    }
    candidate_tool = {
        **active_tool,
        "output_schema": {"type": "object"},
    }

    def archive(manifest):
        payload = BytesIO()
        with ZipFile(payload, "w", compression=ZIP_DEFLATED) as bundle:
            bundle.writestr("skill.yaml", yaml.safe_dump(manifest))
        return payload.getvalue()

    active_archive = archive(
        {"name": "shared_skill", "version": "1.0.0", "default_tool": "run", "tools": [active_tool]}
    )
    candidate_archive = archive(
        {
            "name": "shared_skill",
            "version": "2.0.0",
            "default_tool": "run",
            "tools": [candidate_tool, {"name": "new", "input_schema": {}, "output_schema": {}}],
            "compatibility": {
                "legacy_cbs_rebinding": {"package_digests": [active.digest]}
            },
        }
    )

    class _Delivery:
        binding_definition_ref = "binding-definition:shared.v1"
        binding_definition_digest = "sha256:" + "d" * 64

        @staticmethod
        def to_dict():
            return {
                "logical_entrypoint": "shared.v1",
                "physical_member": "handlers/main.py",
            }

    class _Store:
        @staticmethod
        def read_verified(digest):
            if digest == active.digest:
                return active_archive, SimpleNamespace(
                    ref=active,
                    package_manifest={"files": [{"path": "skill.yaml", "digest": active.manifest_digest}]},
                    binding_deliveries=(),
                )
            return candidate_archive, SimpleNamespace(
                ref=candidate,
                package_manifest={
                    "files": [
                        {
                            "path": "contracts/capability.contract.json",
                            "digest": "sha256:" + "1" * 64,
                        },
                        {
                            "path": "contracts/binding.definition.json",
                            "digest": "sha256:" + "2" * 64,
                        },
                    ]
                },
                binding_deliveries=(_Delivery(),),
            )

    plan = SimpleNamespace(packages=(candidate,))
    bridge = legacy_cbs_shared_skill_rebindings(plan, lock, _Store())
    unresolved, admitted = unresolved_shared_skill_conflicts(plan, lock, _Store())

    assert unresolved == []
    assert admitted == bridge
    assert bridge[0]["schema"] == "adaos.artifact.legacy_cbs_rebinding.v1"
    assert bridge[0]["preserved_tools"] == ["run"]
    assert bridge[0]["policy"] == (
        "exact_legacy_digest_and_consumer_enforceable_tool_abi_superset"
    )


def test_trial_preview_resolves_exact_candidate_as_well_as_legacy_version(tmp_path):
    from adaos.services.artifact_pipeline.trial_activation import TRIAL_ACTIVATION_SCHEMA, TrialActivationStore

    store = TrialActivationStore(tmp_path)
    for index in (1, 2):
        store.save({"schema": TRIAL_ACTIVATION_SCHEMA, "candidate_ref": {"candidate_id": f"candidate-{index}"},
                    "status": "active", "target": {"scenario_id": "example", "webspace_id": "preview"},
                    "release_ref": {"version": "1.0.0"}, "updated_at": str(index)})
    exact = store.find_for_target(scenario_id="example", revision="candidate-1", webspace_id="preview")
    assert exact["candidate_ref"]["candidate_id"] == "candidate-1"
    assert store.find_for_target(scenario_id="example", revision="1.0.0")["candidate_ref"]["candidate_id"] == "candidate-2"
    assert store.find_for_target(scenario_id="example", revision="missing") is None
    assert store.find_for_target(scenario_id="other", revision="candidate-1") is None
    assert store.find_for_target(scenario_id="example", revision="candidate-1", webspace_id="other") is None
    store.update("candidate-1", status="rejected")
    assert store.find_for_target(scenario_id="example", revision="candidate-1") is None


def test_trial_preview_observes_only_its_addressed_candidate(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline.trial_activation import TRIAL_ACTIVATION_SCHEMA, TrialActivationStore

    store = TrialActivationStore(tmp_path)
    record = store.save({"schema": TRIAL_ACTIVATION_SCHEMA, "candidate_ref": {"candidate_id": "candidate-1"},
                         "status": "active", "target": {"scenario_id": "example", "webspace_id": "preview"},
                         "release_ref": {"version": "1.0.0"}, "updated_at": "1"})
    store.save({**record, "candidate_ref": {"candidate_id": "candidate-2"}, "updated_at": "2"})
    original_glob = Path.glob

    def reject_history_scan(path, *args, **kwargs):
        if path == store.root:
            pytest.fail("exactly addressed Trial must not enumerate history")
        return original_glob(path, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", reject_history_scan)
    assert store.find_for_target(scenario_id="example", candidate_id="candidate-1", webspace_id="preview") == record
    assert store.find_for_target(scenario_id="example", candidate_id="1.0.0", revision="1.0.0") is None
    assert store.find_for_target(scenario_id="other", candidate_id="candidate-1") is None
    assert store.find_for_target(scenario_id="example", candidate_id="candidate-1", webspace_id="other") is None
    assert store.find_for_target(scenario_id="example", candidate_id="candidate-1", revision="2.0.0") is None
    store.update("candidate-1", status="rejected")
    assert store.find_for_target(scenario_id="example", candidate_id="candidate-1") is None
    assert store.find_for_target(scenario_id="example", candidate_id="../other") is None


def test_trial_workspace_uses_workspace_shaped_sibling_root(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"

    assert trial_workspace_root(workspace, "candidate-1") == (
        tmp_path / "trials" / "candidate-1"
    ).resolve()
    with pytest.raises(TrialActivationError, match="safe Trial path"):
        trial_workspace_root(workspace, "candidate:1")


def test_trial_workspace_shape_includes_source_and_runtime_roots(tmp_path: Path) -> None:
    trial = ensure_trial_workspace_shape(
        tmp_path / "trials" / "candidate-1"
    )

    assert trial.is_dir()
    for relative in (
        ".adaos",
        ".runtime",
        "projects",
        "scenarios",
        "skills",
        "skills/.runtime",
    ):
        assert (trial / relative).is_dir()


def test_trial_workspace_layout_migrates_legacy_runtime_tree(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    candidate_id = "candidate-1"
    legacy_workspace = legacy_runtime_trial_workspace(workspace, candidate_id)
    (legacy_workspace / "skills" / "demo").mkdir(parents=True)
    (legacy_workspace / "skills" / "demo" / "skill.yaml").write_text(
        "name: demo\nversion: 1.0.0\n",
        encoding="utf-8",
    )
    legacy_wrapper = legacy_runtime_trial_root(workspace, candidate_id)
    (legacy_wrapper / "operation.json").write_text("{}\n", encoding="utf-8")

    canonical, receipt = TrialWorkspaceLayout(
        workspace_root=workspace,
        state_root=state,
    ).ensure(candidate_id)

    assert canonical == trial_workspace_root(workspace, candidate_id)
    assert (canonical / "skills" / "demo" / "skill.yaml").is_file()
    assert not legacy_wrapper.exists()
    assert receipt is not None
    assert receipt["schema"] == TRIAL_WORKSPACE_LAYOUT_SCHEMA
    assert receipt["status"] == "completed"
    assert receipt["source_digest"] == receipt["target_digest"]
    assert (Path(receipt["legacy_archive"]) / "operation.json").is_file()


def test_trial_workspace_layout_migrates_nested_workspace_tree_and_preserves_receipt(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    candidate_id = "candidate-1"
    nested = legacy_workspace_trial_root(workspace, candidate_id)
    (nested / "scenarios" / "demo").mkdir(parents=True)
    (nested / "scenarios" / "demo" / "scenario.yaml").write_text(
        "id: demo\nversion: 1.0.0\n",
        encoding="utf-8",
    )
    receipt_path = state / "trial-layout-migrations" / f"{candidate_id}.json"
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_text(
        "{\n"
        '  "schema": "adaos.trial.workspace_layout.v1",\n'
        '  "candidate_id": "candidate-1",\n'
        '  "status": "completed",\n'
        f'  "canonical_path": "{nested.as_posix()}"\n'
        "}\n",
        encoding="utf-8",
    )

    canonical, receipt = TrialWorkspaceLayout(
        workspace_root=workspace,
        state_root=state,
    ).ensure(candidate_id)

    assert canonical == (tmp_path / "trials" / candidate_id).resolve()
    assert (canonical / "scenarios" / "demo" / "scenario.yaml").is_file()
    assert not nested.exists()
    assert not (workspace / "trials").exists()
    assert receipt is not None
    assert receipt["status"] == "completed"
    assert receipt["source_layout"] == "workspace_child"
    assert receipt["source_digest"] == receipt["target_digest"]
    assert Path(receipt["previous_receipt"]).is_file()


def test_trial_workspace_layout_rejects_divergent_duplicate(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    candidate_id = "candidate-1"
    legacy = legacy_runtime_trial_workspace(workspace, candidate_id)
    canonical = trial_workspace_root(workspace, candidate_id)
    legacy.mkdir(parents=True)
    canonical.mkdir(parents=True)
    (legacy / "value.txt").write_text("legacy", encoding="utf-8")
    (canonical / "value.txt").write_text("canonical", encoding="utf-8")

    with pytest.raises(TrialActivationError, match="diverge"):
        TrialWorkspaceLayout(
            workspace_root=workspace,
            state_root=tmp_path / "state",
        ).ensure(candidate_id)


def test_trial_workspace_layout_resumes_verified_interrupted_move(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from adaos.services.artifact_pipeline import trial_activation

    workspace = tmp_path / "workspace"
    state = tmp_path / "state"
    candidate_id = "candidate-1"
    legacy = legacy_runtime_trial_workspace(workspace, candidate_id)
    legacy.mkdir(parents=True)
    (legacy / "value.txt").write_text("candidate", encoding="utf-8")
    wrapper = legacy_runtime_trial_root(workspace, candidate_id)
    (wrapper / "operation.json").write_text("{}\n", encoding="utf-8")
    original_replace = trial_activation.replace_with_retry
    calls = 0

    def interrupt_archive(source: Path, target: Path, **kwargs) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated interruption")
        original_replace(source, target, **kwargs)

    monkeypatch.setattr(trial_activation, "replace_with_retry", interrupt_archive)
    layout = TrialWorkspaceLayout(workspace_root=workspace, state_root=state)

    with pytest.raises(OSError, match="simulated interruption"):
        layout.ensure(candidate_id)

    canonical, receipt = layout.ensure(candidate_id)

    assert (canonical / "value.txt").read_text(encoding="utf-8") == "candidate"
    assert receipt is not None
    assert receipt["status"] == "completed"
    assert receipt["source_digest"] == receipt["target_digest"]
    assert (Path(receipt["legacy_archive"]) / "operation.json").is_file()


def test_trial_workspace_layout_does_not_modify_stable_workspace_git_exclude(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    exclude = workspace / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_text("# local rules\n.cache/\n", encoding="utf-8")
    layout = TrialWorkspaceLayout(
        workspace_root=workspace,
        state_root=tmp_path / "state",
    )

    layout.ensure("candidate-1")
    layout.ensure("candidate-2")

    assert exclude.read_text(encoding="utf-8") == "# local rules\n.cache/\n"
    assert layout.canonical("candidate-1") == (
        tmp_path / "trials" / "candidate-1"
    ).resolve()
