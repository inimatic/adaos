from __future__ import annotations

import json
import os
import copy
import io
import shutil
import threading
import time
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from adaos.domain.artifact_release import ArtifactSourceRef, WorkspaceLock
from adaos.services.artifact_pipeline import (
    ACTIVATION_PHASES,
    ActivationConflictError,
    ActivationError,
    ActivationReplayBlocked,
    ContentAddressedPackageStore,
    DependencyRequirement,
    PackageCatalog,
    WorkspaceActivationManager,
    build_artifact_package,
    build_project_release,
)
from adaos.services.builder.governed import builder_change_definition


def _source() -> ArtifactSourceRef:
    return ArtifactSourceRef(
        forge="github",
        repository="inimatic/adaos-registry",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=("scenarios/recipes/",),
    )


def _built_scenario(
    root: Path,
    *,
    version: str,
    marker: str,
    scenario_id: str = "recipes",
):
    scenario = root / f"source-{marker}"
    scenario.mkdir(parents=True)
    (scenario / "scenario.yaml").write_text(
        f"id: {scenario_id}\nversion: {version}\ntitle: Recipes\n",
        encoding="utf-8",
    )
    (scenario / "webui.json").write_text(
        json.dumps({"marker": marker}) + "\n",
        encoding="utf-8",
    )
    return build_artifact_package(scenario, kind="scenario", source_ref=_source())


def _built_workflow_scenario(
    root: Path,
    *,
    version: str,
    marker: str,
    definition_version: str = "1.0.0",
    state_label: str = "Prototype",
):
    scenario = root / f"workflow-source-{marker}"
    scenario.mkdir(parents=True)
    (scenario / "scenario.yaml").write_text(
        f"id: recipes\nversion: {version}\nworkflow:\n  manifest: workflow.json\n",
        encoding="utf-8",
    )
    definition = copy.deepcopy(builder_change_definition())
    definition["definition_version"] = definition_version
    definition["states"][0]["label"] = state_label
    (scenario / "workflow.json").write_text(
        json.dumps(definition, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (scenario / "webui.json").write_text(
        json.dumps({"marker": marker}) + "\n",
        encoding="utf-8",
    )
    return build_artifact_package(scenario, kind="scenario", source_ref=_source())


def _plan(built, *, permissions=(), migrations=()):
    return build_project_release(
        project_id="recipes",
        version=built.ref.version,
        source_ref=_source(),
        components=(built.ref,),
        catalog=PackageCatalog(),
        permissions=permissions,
        migrations=migrations,
    )


def _built_skill(root: Path, *, version: str, marker: str, name: str = 'shopping'):
    skill = root / f"skill-{marker}"
    skill.mkdir(parents=True)
    (skill / "skill.yaml").write_text(
        f"name: {name}\nversion: {version}\n",
        encoding="utf-8",
    )
    (skill / "handler.py").write_text(f"MARKER = {marker!r}\n", encoding="utf-8")
    return build_artifact_package(skill, kind="skill", source_ref=_source())


def _built_cbs_skill(root: Path, *, version: str, marker: str):
    skill = root / f"cbs-skill-{marker}"
    (skill / "contracts").mkdir(parents=True)
    (skill / "handlers").mkdir()
    (skill / "handlers" / "main.py").write_text(
        f"MARKER = {marker!r}\n", encoding="utf-8"
    )
    (skill / "skill.yaml").write_text(
        f"""\
name: shared_mail_provider
version: {version}
capabilities: [providers.google.gmail]
tools:
  - name: list_messages
    input_schema:
      type: object
      additionalProperties: false
    output_schema:
      type: object
      required: [items]
      properties:
        items: {{type: array}}
      additionalProperties: false
""",
        encoding="utf-8",
    )
    (skill / "contracts" / "provider.cbs.yaml").write_text(
        """\
schema: adaos.cbs.provider_authoring.v1
authorship:
  origin: builder_inferred
capability:
  ref: capability:mail.messages.manage
  version: 1.0.0
  title: Manage mail messages
  operations:
    - operation_id: list_messages
      tool: list_messages
      errors: [permission_denied]
  authority_requirements: [providers.google.gmail]
binding:
  ref: binding-definition:mail.messages.google-gmail
  version: 1.0.0
  entry_protocol: adaos.skill.tools.v1
  logical_entrypoint: mail.messages.google
  physical_member: handlers/main.py
  modes: [production]
  profile_classes: [local]
  provider_features: [oauth_pkce]
  conformance_obligations: [capability_conformance]
""",
        encoding="utf-8",
    )
    return build_artifact_package(skill, kind="skill", source_ref=_source())


def _plan_with_skill(scenario, skill):
    return build_project_release(
        project_id="recipes",
        version=scenario.ref.version,
        source_ref=_source(),
        components=(scenario.ref,),
        catalog=PackageCatalog((skill.ref,)),
        requirements_by_package={
            scenario.ref.digest: (
                DependencyRequirement("skill", "shopping", skill.ref.version),
            )
        },
    )


def _plan_with_cbs_skill(scenario, skill, *, project_id: str):
    return build_project_release(
        project_id=project_id,
        version=scenario.ref.version,
        source_ref=_source(),
        components=(scenario.ref,),
        catalog=PackageCatalog((skill.ref,)),
        requirements_by_package={
            scenario.ref.digest: (
                DependencyRequirement(
                    "skill", "shared_mail_provider", skill.ref.version
                ),
            )
        },
    )


def _skill_plan(skill):
    return build_project_release(
        project_id="shopping",
        version=skill.ref.version,
        source_ref=_source(),
        components=(skill.ref,),
        catalog=PackageCatalog(),
    )


def _manager(tmp_path: Path, *, delayed_verification_seconds: float = 30):
    store = ContentAddressedPackageStore(tmp_path / "package-store")
    manager = WorkspaceActivationManager(
        workspace_root=tmp_path / "workspace",
        package_store=store,
        state_root=tmp_path / "state",
        delayed_verification_seconds=delayed_verification_seconds,
    )
    return store, manager


def _activate(manager: WorkspaceActivationManager, plan, **kwargs):
    if kwargs.get("reload_runtime") is None:
        kwargs.setdefault(
            "reload_policy",
            {
                "mode": "skip",
                "approved_by": "pytest.artifact_activation",
                "reason": "test Workspace has no attached runtime",
            },
        )
    if kwargs.get("health_check") is None:
        kwargs.setdefault(
            "health_policy",
            {
                "mode": "skip",
                "approved_by": "pytest.artifact_activation",
                "reason": "test case does not exercise live runtime health",
            },
        )
    return manager.activate(plan, **kwargs)


def test_preflight_reports_a_package_pinned_as_another_projects_root(tmp_path):
    from adaos.services.artifact_pipeline.activation import WorkspaceSlotPackageConflict

    current = _built_skill(tmp_path, version='1.0.7', marker='current-root')
    admin = _built_skill(tmp_path, version='1.0.0', marker='provider-admin', name='shopping_admin')
    required = _built_skill(tmp_path, version='1.0.6', marker='older-dependency')
    scenario = _built_scenario(tmp_path, version='1.0.0', marker='consumer')
    store, manager = _manager(tmp_path)
    for package in (current, admin, required, scenario):
        store.put(package.archive_bytes)
    active_plan = build_project_release(project_id='shopping', version='1.0.7', source_ref=_source(),
        components=(current.ref, admin.ref), catalog=PackageCatalog())
    _activate(manager, active_plan, slot_id='shopping', idempotency_key='current-root')
    before = manager.load_lock()

    with pytest.raises(WorkspaceSlotPackageConflict) as rejected:
        manager.admit_release_candidate(_plan_with_skill(scenario, required), slot_id='recipes')

    with pytest.raises(WorkspaceSlotPackageConflict) as reconciliation:
        manager.verify_reconciliation_dependencies(_plan_with_skill(scenario, required), slot_id='recipes')
    assert reconciliation.value.conflict == rejected.value.conflict
    assert rejected.value.conflict == {
        'component_ref': 'skill:shopping', 'project_id': 'shopping', 'slot_id': 'shopping',
        'active_version': '1.0.7', 'active_digest': current.ref.digest,
        'candidate_version': '1.0.6', 'candidate_digest': required.ref.digest,
    }
    assert manager.load_lock() == before
    assert (tmp_path / 'workspace/skills/shopping/handler.py').read_text() == "MARKER = 'current-root'\n"

def _exercise_workspace_local_staging(tmp_path: Path, workspace: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="volume-first")
    second = _built_scenario(tmp_path, version="1.0.1", marker="volume-second")
    store = ContentAddressedPackageStore(tmp_path / "packages")
    for built in (first, second):
        store.put(built.archive_bytes)
    manager = WorkspaceActivationManager(workspace_root=workspace, package_store=store,
        state_root=tmp_path / "authority", workspace_local_staging=True)
    assert manager.operations_root.is_relative_to(tmp_path / "authority")
    assert manager.staging_root.is_relative_to(workspace)
    assert manager.backups_root.is_relative_to(workspace)
    initial = _activate(manager, _plan(first), idempotency_key="volume-first")
    with pytest.raises(ActivationError, match="health check failed"):
        _activate(manager, _plan(second), idempotency_key="volume-failed-upgrade",
                  health_check=lambda _lock: False)
    assert manager.load_lock() == initial.workspace_lock
    target = workspace / "scenarios/recipes/webui.json"
    assert json.loads(target.read_text()) == {"marker": "volume-first"}
    failed = json.loads(manager.operation_path(manager.operation_id("volume-failed-upgrade")).read_text())
    assert failed["status"] == "failed"
    upgraded = _activate(manager, _plan(second), idempotency_key="volume-successful-upgrade")
    assert json.loads(target.read_text()) == {"marker": "volume-second"}
    replay = _activate(manager, _plan(second), idempotency_key="volume-successful-upgrade")
    assert replay.idempotent_replay is True
    assert replay.workspace_lock == upgraded.workspace_lock
    # Recovery after a process restart uses the same local staging layout.
    reopened = WorkspaceActivationManager(workspace_root=workspace, package_store=store,
        state_root=tmp_path / "authority", workspace_local_staging=True)
    assert reopened.staging_root == manager.staging_root
    assert reopened.backups_root == manager.backups_root
    assert reopened.load_lock() == upgraded.workspace_lock


def test_workspace_local_staging_keeps_atomic_effects_with_workspace(tmp_path: Path) -> None:
    _exercise_workspace_local_staging(tmp_path, tmp_path / "volume/workspace")


@pytest.mark.skipif(os.name != "posix", reason="requires two real POSIX filesystems")
def test_workspace_local_staging_across_real_filesystems(tmp_path: Path) -> None:
    volume = Path(os.environ.get("ADAOS_TEST_VOLUME_ROOT", "/dev/shm"))
    if not volume.is_dir() or volume.stat().st_dev == tmp_path.stat().st_dev:
        pytest.skip("a separate fixture filesystem is unavailable")
    with tempfile.TemporaryDirectory(prefix="adaos-activation-test-", dir=volume) as fixture:
        workspace = Path(fixture) / "workspace"
        _exercise_workspace_local_staging(tmp_path, workspace)
        assert (workspace / ".adaos/artifact_pipeline/staging").stat().st_dev != tmp_path.stat().st_dev


def test_activation_installs_empty_workspace_and_is_idempotent(tmp_path: Path) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="one")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)

    result = _activate(manager,
        _plan(built),
        idempotency_key="install-recipes-1.0.0",
        health_check=lambda lock: lock.slots[0].release == "recipes@1.0.0",
    )

    target = tmp_path / "workspace" / "scenarios" / "recipes"
    assert json.loads((target / "webui.json").read_text(encoding="utf-8")) == {"marker": "one"}
    assert result.workspace_lock.lock_revision == 1
    assert manager.load_lock() == result.workspace_lock
    histories = list((tmp_path / "workspace" / ".adaos" / "lock-history").glob("*.json"))
    assert len(histories) == 1
    history_status = json.loads(
        histories[0].with_suffix(".status").read_text(encoding="utf-8")
    )
    assert history_status["status"] == "active"
    assert history_status["lock_digest"] == result.workspace_lock.to_dict()["lock_digest"]
    operation = json.loads(manager.operation_path(result.operation_id).read_text(encoding="utf-8"))
    assert [event["phase"] for event in operation["events"]] == list(ACTIVATION_PHASES)
    assert operation["permission_decision"]["reason"] == "no_introduced_permissions"
    assert operation["migration_execution"]["status"] == "not_required"
    assert operation["reload_receipt"]["status"] == "skipped"
    assert operation["reload_receipt"]["approved_by"] == "pytest.artifact_activation"
    assert operation["health_receipt"]["status"] == "passed"
    assert operation["delayed_verification"]["status"] == "pending"
    assert operation["delayed_verification"]["expected_lock_digest"] == (
        result.workspace_lock.to_dict()["lock_digest"]
    )
    assert operation["lock_history"]["status"] == "active"
    assert result.delayed_verification_id == operation["delayed_verification"]["observation_id"]

    operation["lock_history"]["status"] = "pending"
    manager.operation_path(result.operation_id).write_text(
        json.dumps(operation),
        encoding="utf-8",
    )
    history_status["status"] = "pending"
    histories[0].with_suffix(".status").write_text(
        json.dumps(history_status),
        encoding="utf-8",
    )
    replay = _activate(manager, _plan(built), idempotency_key="install-recipes-1.0.0")
    assert replay.idempotent_replay is True
    assert replay.workspace_lock.lock_revision == 1
    assert replay.delayed_verification_id == result.delayed_verification_id
    reconciled = json.loads(
        histories[0].with_suffix(".status").read_text(encoding="utf-8")
    )
    assert reconciled["status"] == "active"


def test_workflow_candidate_generation_is_bound_into_atomic_activation(tmp_path: Path) -> None:
    built = _built_workflow_scenario(
        tmp_path,
        version="1.0.0",
        marker="workflow-bound",
    )
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)

    result = _activate(
        manager,
        _plan(built),
        idempotency_key="workflow-bound-generation",
    )

    operation = json.loads(
        manager.operation_path(result.operation_id).read_text(encoding="utf-8")
    )
    candidate = operation["workflow_candidate"]
    assert candidate["status"] == "admitted"
    assert candidate["candidate_generation_digest"].startswith("sha256:")
    assert candidate["workflows"][0]["definition"] == built.ref.workflow_lock.to_dict()
    assert candidate["workflows"][0]["binding_digest"] == (
        built.ref.workflow_binding_digest
    )
    assert result.workspace_lock.components[0].workflow_binding_digest == (
        built.ref.workflow_binding_digest
    )


def test_same_version_workflow_mutation_is_rejected_before_workspace_switch(
    tmp_path: Path,
) -> None:
    first = _built_workflow_scenario(
        tmp_path,
        version="1.0.0",
        marker="workflow-v1",
    )
    second = _built_workflow_scenario(
        tmp_path,
        version="1.1.0",
        marker="workflow-mutated",
        state_label="Changed without definition version",
    )
    store, manager = _manager(tmp_path)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    initial = _activate(manager, _plan(first), idempotency_key="workflow-v1")

    with pytest.raises(ActivationError, match="without a definition version bump"):
        _activate(manager, _plan(second), idempotency_key="workflow-mutated")

    assert manager.load_lock() == initial.workspace_lock
    assert json.loads(
        (tmp_path / "workspace" / "scenarios" / "recipes" / "webui.json").read_text(
            encoding="utf-8"
        )
    ) == {"marker": "workflow-v1"}


def test_versioned_workflow_migration_and_failed_health_roll_back_as_one_generation(
    tmp_path: Path,
) -> None:
    first = _built_workflow_scenario(
        tmp_path,
        version="1.0.0",
        marker="workflow-before",
    )
    second = _built_workflow_scenario(
        tmp_path,
        version="2.0.0",
        marker="workflow-after",
        definition_version="1.1.0",
        state_label="Prototype vNext",
    )
    migration = {
        "id": "recipes-workflow-1.1.0",
        "workflow_component": "scenario:recipes",
        "from_definition_digest": first.ref.workflow_lock.digest,
        "to_definition_digest": second.ref.workflow_lock.digest,
        "rollback": {
            "supported": True,
            "procedure_ref": "recipes.workflow.rollback_1_1_0",
        },
    }
    store, manager = _manager(tmp_path)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    initial = _activate(manager, _plan(first), idempotency_key="workflow-before")
    rollback_requests: list[dict[str, object]] = []

    with pytest.raises(ActivationError, match="health check failed"):
        _activate(
            manager,
            _plan(second, migrations=(migration,)),
            idempotency_key="workflow-upgrade-failed-health",
            migration_executor=lambda request: {
                "status": "completed",
                "checkpoint": "workflow-instances-before-1.1.0",
                "request_digest": request["release_digest"],
            },
            migration_rollback=lambda request: (
                rollback_requests.append(dict(request))
                or {"status": "rolled_back", "checkpoint": "workflow-instances-before-1.1.0"}
            ),
            health_check=lambda _lock: False,
        )

    assert rollback_requests
    assert manager.load_lock() == initial.workspace_lock
    assert json.loads(
        (tmp_path / "workspace" / "scenarios" / "recipes" / "webui.json").read_text(
            encoding="utf-8"
        )
    ) == {"marker": "workflow-before"}


def test_failure_after_history_write_marks_history_rolled_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="history-rollback")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)

    def fail_schedule(*_args, **_kwargs):
        raise RuntimeError("simulated failure after history write")

    monkeypatch.setattr(manager, "_schedule_delayed_verification", fail_schedule)

    with pytest.raises(ActivationError, match="simulated failure after history write"):
        _activate(manager, _plan(built), idempotency_key="history-rollback")

    assert manager.load_lock() is None
    assert not (tmp_path / "workspace" / "scenarios" / "recipes").exists()
    histories = list(manager.lock_history_root.glob("*.json"))
    assert len(histories) == 1
    status = json.loads(histories[0].with_suffix(".status").read_text(encoding="utf-8"))
    assert status["status"] == "rolled_back"
    operation = json.loads(
        manager.operation_path(manager.operation_id("history-rollback")).read_text(
            encoding="utf-8"
        )
    )
    assert operation["status"] == "failed"
    assert operation["lock_history"]["status"] == "rolled_back"


def test_delayed_verification_checks_exact_lock_and_materialized_content(
    tmp_path: Path,
) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="observed")
    store, manager = _manager(tmp_path, delayed_verification_seconds=0)
    store.put(built.archive_bytes)
    result = _activate(
        manager,
        _plan(built),
        idempotency_key="delayed-observation",
    )

    observations = manager.run_due_delayed_verifications(
        now=datetime.now(timezone.utc),
    )

    assert len(observations) == 1
    observation = observations[0]
    assert observation["status"] == "passed"
    assert observation["observed_lock_digest"] == result.workspace_lock.to_dict()[
        "lock_digest"
    ]
    assert observation["receipt"]["components"][0]["package"] == "scenario:recipes"
    assert observation["receipt"]["components"][0]["files"] == 2
    assert not list(manager.pending_observations_root.glob("*.json"))


def test_delayed_verification_records_tamper_without_automatic_rollback(
    tmp_path: Path,
) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="tamper")
    store, manager = _manager(tmp_path, delayed_verification_seconds=0)
    store.put(built.archive_bytes)
    result = _activate(
        manager,
        _plan(built),
        idempotency_key="delayed-tamper",
    )
    target = tmp_path / "workspace" / "scenarios" / "recipes" / "webui.json"
    target.write_text('{"marker":"changed"}\n', encoding="utf-8")

    observation = manager.run_delayed_verification(
        result.operation_id,
        force=True,
    )

    assert observation["status"] == "failed"
    assert "materialized package file" in observation["error"]
    assert observation["receipt"]["status"] == "failed"
    assert observation["receipt"]["checked_component_count"] == 0
    assert observation["receipt"]["failed_component_count"] == 1
    assert observation["receipt"]["total_component_count"] == 1
    assert observation["receipt"]["failures"][0]["package"] == "scenario:recipes"
    assert manager.load_lock() == result.workspace_lock
    assert json.loads(target.read_text(encoding="utf-8")) == {"marker": "changed"}
    assert not list(manager.pending_observations_root.glob("*.json"))


def test_delayed_verification_reports_every_component_failure(
    tmp_path: Path,
) -> None:
    first = _built_scenario(
        tmp_path / "first",
        scenario_id="recipes",
        version="1.0.0",
        marker="first",
    )
    second = _built_scenario(
        tmp_path / "second",
        scenario_id="shopping",
        version="1.0.0",
        marker="second",
    )
    store, manager = _manager(tmp_path, delayed_verification_seconds=0)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    plan = build_project_release(
        project_id="kitchen",
        version="1.0.0",
        source_ref=_source(),
        components=(first.ref, second.ref),
        catalog=PackageCatalog(),
    )
    result = _activate(
        manager,
        plan,
        idempotency_key="delayed-multiple-tamper",
    )
    shutil.rmtree(tmp_path / "workspace" / "scenarios" / "recipes")
    (tmp_path / "workspace" / "scenarios" / "shopping" / "webui.json").write_text(
        '{"marker":"changed"}\n',
        encoding="utf-8",
    )

    observation = manager.run_delayed_verification(result.operation_id, force=True)

    assert observation["status"] == "failed"
    receipt = observation["receipt"]
    assert receipt["checked_component_count"] == 0
    assert receipt["failed_component_count"] == 2
    assert receipt["total_component_count"] == 2
    assert [failure["package"] for failure in receipt["failures"]] == [
        "scenario:recipes",
        "scenario:shopping",
    ]


def test_delayed_verification_ignores_legacy_packaged_workspace_host_metadata(
    tmp_path: Path,
) -> None:
    scenario = tmp_path / "legacy-host-metadata"
    scenario.mkdir(parents=True)
    (scenario / "scenario.yaml").write_text(
        "id: recipes\nversion: 1.0.0\ntitle: Recipes\n",
        encoding="utf-8",
    )
    (scenario / "webui.json").write_text('{"marker":"host-metadata"}\n', encoding="utf-8")
    (scenario / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")

    # Simulate a package built before workspace host metadata was removed from
    # the canonical build inputs. Verification must continue to admit its
    # immutable archive, while the installed host-owned file stays outside the
    # delayed component-integrity boundary.
    from adaos.services.artifact_pipeline import packages as package_module

    original = package_module._WORKSPACE_HOST_METADATA_FILES
    package_module._WORKSPACE_HOST_METADATA_FILES = set()
    try:
        built = build_artifact_package(scenario, kind="scenario", source_ref=_source())
    finally:
        package_module._WORKSPACE_HOST_METADATA_FILES = original
    with zipfile.ZipFile(io.BytesIO(built.archive_bytes), mode="r") as archive:
        assert ".gitignore" in archive.namelist()

    store, manager = _manager(tmp_path, delayed_verification_seconds=0)
    store.put(built.archive_bytes)
    result = _activate(
        manager,
        _plan(built),
        idempotency_key="legacy-host-metadata",
    )
    installed = tmp_path / "workspace" / "scenarios" / "recipes" / ".gitignore"
    installed.write_bytes(b"__pycache__/\r\n")

    observation = manager.run_delayed_verification(result.operation_id, force=True)

    assert observation["status"] == "passed"
    receipt = observation["receipt"]["components"][0]
    assert receipt["files"] == 2
    assert receipt["skipped_host_metadata_files"] == 1


def test_delayed_verification_marks_moved_lock_as_superseded(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="first-observation")
    second = _built_scenario(tmp_path, version="2.0.0", marker="second-observation")
    store, manager = _manager(tmp_path, delayed_verification_seconds=3600)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    initial = _activate(manager, _plan(first), idempotency_key="observation-first")
    current = _activate(manager, _plan(second), idempotency_key="observation-second")

    observation = manager.run_delayed_verification(
        initial.operation_id,
        force=True,
    )

    assert observation["status"] == "superseded"
    assert observation["reason"] == "workspace_lock_moved"
    assert observation["observed_lock_digest"] == current.workspace_lock.to_dict()[
        "lock_digest"
    ]
    assert not (
        manager.pending_observations_root
        / f"{initial.delayed_verification_id}.json"
    ).exists()


def test_activation_requires_explicit_reload_and_health_policy(tmp_path: Path) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="policy-required")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)

    with pytest.raises(ActivationError, match="runtime reload requires"):
        manager.activate(_plan(built), idempotency_key="missing-runtime-policy")

    assert manager.load_lock() is None
    assert not (tmp_path / "workspace" / "scenarios" / "recipes").exists()


def test_failed_health_rolls_back_files_and_lock_and_cannot_auto_replay(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="one")
    second = _built_scenario(tmp_path, version="1.1.0", marker="two")
    store, manager = _manager(tmp_path)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    initial = _activate(manager, _plan(first), idempotency_key="initial")

    with pytest.raises(ActivationError, match="health check failed"):
        _activate(manager,
            _plan(second),
            idempotency_key="upgrade-fails",
            health_check=lambda lock: False,
        )

    target = tmp_path / "workspace" / "scenarios" / "recipes"
    assert json.loads((target / "webui.json").read_text(encoding="utf-8")) == {"marker": "one"}
    assert manager.load_lock() == initial.workspace_lock
    assert not list((tmp_path / "state" / "artifact_pipeline" / "backups").rglob("recipes"))

    with pytest.raises(ActivationReplayBlocked, match="explicitly new idempotency key"):
        _activate(manager, _plan(second), idempotency_key="upgrade-fails")


def test_removed_dependency_is_pruned_from_lock_and_workspace(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="with-skill")
    second = _built_scenario(tmp_path, version="1.1.0", marker="without-skill")
    skill = _built_skill(tmp_path, version="1.0.0", marker="shared")
    store, manager = _manager(tmp_path)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    store.put(skill.archive_bytes)
    _activate(manager, _plan_with_skill(first, skill), idempotency_key="with-skill")
    skill_target = tmp_path / "workspace" / "skills" / "shopping"
    assert skill_target.is_dir()

    result = _activate(manager, _plan(second), idempotency_key="without-skill")

    assert {item.key for item in result.workspace_lock.components} == {"scenario:recipes"}
    assert result.workspace_lock.bindings == ()
    assert not skill_target.exists()
    operation = json.loads(manager.operation_path(result.operation_id).read_text(encoding="utf-8"))
    assert operation["component_plan"]["removed"] == ["skill:shopping"]


def test_retire_project_slot_releases_only_reviewed_packages_and_is_idempotent(tmp_path: Path) -> None:
    consumer = _built_scenario(tmp_path, version="1.0.0", marker="retiring-consumer")
    shared = _built_skill(tmp_path, version="1.0.0", marker="shared-provider")
    successor = _built_skill(tmp_path, version="1.1.0", marker="updated-provider")
    store, manager = _manager(tmp_path)
    for package in (consumer, shared, successor):
        store.put(package.archive_bytes)
    _activate(manager, _skill_plan(shared), slot_id="shopping", idempotency_key="shared")
    retired_release = _plan_with_skill(consumer, shared)
    activated = _activate(manager, retired_release, slot_id="recipes", idempotency_key="dependent")
    removable = {package.ref.key: package.ref.digest for package in (consumer, shared)}

    with pytest.raises(ActivationConflictError, match="Workspace slot changed"):
        manager.retire_project_slot("recipes", "sha256:" + "a" * 64, removable_packages=removable)
    assert manager.load_lock().to_dict() == activated.workspace_lock.to_dict()

    previous, current = manager.retire_project_slot(
        "recipes", retired_release.release.release_digest, removable_packages=removable,
    )
    assert previous.to_dict() == activated.workspace_lock.to_dict()
    assert current.lock_revision == previous.lock_revision + 1
    assert current.previous_lock_revision == previous.lock_revision
    assert current.slots == tuple(slot for slot in previous.slots if slot.project_id == "shopping")
    assert current.components == (shared.ref,)
    assert current.bindings == ()

    seen, unchanged = manager.retire_project_slot(
        "recipes", retired_release.release.release_digest, removable_packages=removable,
    )
    assert seen is unchanged and unchanged == manager.load_lock()
    updated = _activate(manager, _skill_plan(successor), slot_id="shopping", idempotency_key="update-shared")
    assert updated.workspace_lock.components == (successor.ref,)


def test_retained_dependency_source_is_not_replaced_by_project_upgrade(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="first")
    second = _built_scenario(tmp_path, version="1.1.0", marker="second")
    skill = _built_skill(tmp_path, version="1.0.0", marker="shared")
    store, manager = _manager(tmp_path)
    for built in (first, second, skill):
        store.put(built.archive_bytes)
    _activate(manager, _plan_with_skill(first, skill), idempotency_key="shared-base")

    skill_target = tmp_path / "workspace" / "skills" / "shopping"
    local_source = skill_target / "tests" / "local_change.py"
    local_source.parent.mkdir()
    local_source.write_text("LOCAL = True\n", encoding="utf-8")

    result = _activate(
        manager,
        _plan_with_skill(second, skill),
        idempotency_key="scenario-only-upgrade",
    )

    assert local_source.read_text(encoding="utf-8") == "LOCAL = True\n"
    operation = json.loads(
        manager.operation_path(result.operation_id).read_text(encoding="utf-8")
    )
    assert operation["component_plan"]["retained"] == ["skill:shopping"]
    assert [move["package"] for move in operation["moves"]] == ["scenario:recipes"]


def test_missing_retained_dependency_is_repaired_from_locked_package(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="first")
    second = _built_scenario(tmp_path, version="1.1.0", marker="second")
    skill = _built_skill(tmp_path, version="1.0.0", marker="shared")
    store, manager = _manager(tmp_path)
    for built in (first, second, skill):
        store.put(built.archive_bytes)
    _activate(manager, _plan_with_skill(first, skill), idempotency_key="shared-base")

    skill_target = tmp_path / "workspace" / "skills" / "shopping"
    shutil.rmtree(skill_target)

    preview = manager.plan_activation(
        _plan_with_skill(second, skill),
        slot_id="primary",
    )
    assert preview["component_changes"]["repair"] == ["skill:shopping"]

    result = _activate(
        manager,
        _plan_with_skill(second, skill),
        idempotency_key="scenario-upgrade-repairs-skill",
    )

    assert skill_target.is_dir()
    assert (skill_target / "handler.py").read_text(encoding="utf-8") == (
        "MARKER = 'shared'\n"
    )
    operation = json.loads(
        manager.operation_path(result.operation_id).read_text(encoding="utf-8")
    )
    assert operation["component_plan"]["repair"] == ["skill:shopping"]
    assert {move["package"] for move in operation["moves"]} == {
        "scenario:recipes",
        "skill:shopping",
    }


def test_release_activation_does_not_repair_unrelated_workspace_components(tmp_path):
    unrelated = _built_scenario(tmp_path, version='1.0.0', marker='other', scenario_id='other')
    first = _built_scenario(tmp_path, version='1.0.0', marker='first')
    second = _built_scenario(tmp_path, version='1.1.0', marker='second')
    store, manager = _manager(tmp_path)
    for built in (unrelated, first, second):
        store.put(built.archive_bytes)
    other_plan = build_project_release(project_id='other', version='1.0.0', source_ref=_source(),
                                       components=(unrelated.ref,), catalog=PackageCatalog())
    _activate(manager, other_plan, slot_id='other', idempotency_key='other')
    _activate(manager, _plan(first), idempotency_key='first')
    target = tmp_path / 'workspace/scenarios/other/webui.json'
    target.write_text('{"user_edit": true}', encoding='utf8')
    store.package_path(unrelated.ref.digest).unlink()
    preview = manager.plan_activation(_plan(second))
    assert 'scenario:other' in preview['component_changes']['retained']
    assert 'scenario:other' not in preview['component_changes'].get('repair', [])
    result = _activate(manager, _plan(second), idempotency_key='second',
                       fetch_package=lambda _: pytest.fail('must not fetch an unrelated package'))
    assert json.loads(target.read_text(encoding='utf8')) == {'user_edit': True}
    assert any(slot.project_id == 'other' for slot in result.workspace_lock.slots)


def test_active_workspace_lock_materialization_can_be_reconciled_without_release_change(
    tmp_path: Path,
) -> None:
    scenario = _built_scenario(tmp_path, version="1.0.0", marker="locked")
    skill = _built_skill(tmp_path, version="1.0.0", marker="locked")
    store, manager = _manager(tmp_path)
    for built in (scenario, skill):
        store.put(built.archive_bytes)
    activated = _activate(
        manager,
        _plan_with_skill(scenario, skill),
        idempotency_key="active-materialization-base",
    )
    expected_lock = activated.workspace_lock.to_dict()["lock_digest"]
    shutil.rmtree(tmp_path / "workspace" / "scenarios" / "recipes")
    (tmp_path / "workspace" / "skills" / "shopping" / "handler.py").write_text(
        "DRIFTED = True\n",
        encoding="utf-8",
    )

    receipt = manager.restore_active_materializations()

    assert receipt["ok"] is True
    assert receipt["lock_digest"] == expected_lock
    assert receipt["checked"] == ["scenario:recipes", "skill:shopping"]
    assert receipt["repaired"] == ["scenario:recipes", "skill:shopping"]
    assert json.loads(
        (tmp_path / "workspace" / "scenarios" / "recipes" / "webui.json").read_text(
            encoding="utf-8"
        )
    ) == {"marker": "locked"}
    assert (
        tmp_path / "workspace" / "skills" / "shopping" / "handler.py"
    ).read_text(encoding="utf-8") == "MARKER = 'locked'\n"
    assert manager.load_lock() == activated.workspace_lock


def test_project_release_consolidates_replaced_standalone_component_slot(
    tmp_path: Path,
) -> None:
    standalone = _built_skill(tmp_path, version="1.0.0", marker="standalone")
    replacement = _built_skill(tmp_path, version="1.1.0", marker="project-owned")
    scenario = _built_scenario(tmp_path, version="1.0.0", marker="project")
    store, manager = _manager(tmp_path)
    for built in (standalone, replacement, scenario):
        store.put(built.archive_bytes)

    _activate(
        manager,
        _skill_plan(standalone),
        idempotency_key="standalone-skill",
        slot_id="shopping",
    )
    plan = manager.plan_activation(
        _plan_with_skill(scenario, replacement),
        slot_id="recipes",
    )

    assert plan["slot_changes"]["removed"] == [
        {
            "slot_id": "shopping",
            "project_id": "shopping",
            "release": "shopping@1.0.0",
            "release_digest": _skill_plan(standalone).release.release_digest,
            "reason": "consolidated_into_target_release",
        }
    ]

    result = _activate(
        manager,
        _plan_with_skill(scenario, replacement),
        idempotency_key="project-release",
        slot_id="recipes",
    )

    assert [(item.slot_id, item.project_id) for item in result.workspace_lock.slots] == [
        ("recipes", "recipes")
    ]
    active = {item.key: item.version for item in result.workspace_lock.components}
    assert active == {"scenario:recipes": "1.0.0", "skill:shopping": "1.1.0"}
    operation = json.loads(
        manager.operation_path(result.operation_id).read_text(encoding="utf-8")
    )
    assert operation["slot_plan"]["removed"][0]["project_id"] == "shopping"


def test_contract_preserving_shared_provider_upgrade_rebinds_active_consumers(
    tmp_path: Path,
) -> None:
    first_consumer = _built_scenario(
        tmp_path,
        version="1.0.0",
        marker="consumer-one",
        scenario_id="consumer_one",
    )
    second_consumer = _built_scenario(
        tmp_path,
        version="1.0.0",
        marker="consumer-two",
        scenario_id="consumer_two",
    )
    provider_v1 = _built_cbs_skill(
        tmp_path, version="1.0.0", marker="provider-one"
    )
    provider_v2 = _built_cbs_skill(
        tmp_path, version="1.1.0", marker="provider-two"
    )
    first_plan = _plan_with_cbs_skill(
        first_consumer, provider_v1, project_id="consumer_one"
    )
    second_plan = _plan_with_cbs_skill(
        second_consumer, provider_v2, project_id="consumer_two"
    )
    store, manager = _manager(tmp_path)
    for built in (first_consumer, second_consumer, provider_v1, provider_v2):
        store.put(built.archive_bytes)

    _activate(
        manager,
        first_plan,
        idempotency_key="consumer-one-v1",
        slot_id="consumer_one",
    )
    admission = manager.admit_release_candidate(
        second_plan,
        slot_id="consumer_two",
    )
    assert admission["status"] == "admitted"
    assert admission["shared_skill_rebindings"][0]["active_consumers"] == [
        "scenario:consumer_one"
    ]
    result = _activate(
        manager,
        second_plan,
        idempotency_key="consumer-two-provider-v2",
        slot_id="consumer_two",
    )

    components = {item.key: item for item in result.workspace_lock.components}
    assert components["skill:shared_mail_provider"].digest == provider_v2.ref.digest
    assert {item.slot_id for item in result.workspace_lock.slots} == {
        "consumer_one",
        "consumer_two",
    }
    provider_bindings = [
        item
        for item in result.workspace_lock.bindings
        if item.dependency == "skill:shared_mail_provider"
    ]
    assert {item.consumer for item in provider_bindings} == {
        "scenario:consumer_one",
        "scenario:consumer_two",
    }
    assert {item.package_digest for item in provider_bindings} == {
        provider_v2.ref.digest
    }
    operation = json.loads(
        manager.operation_path(result.operation_id).read_text(encoding="utf-8")
    )
    assert operation["shared_skill_rebindings"][0]["status"] == "admissible"
    assert operation["shared_skill_rebindings"][0]["active_consumers"] == [
        "scenario:consumer_one"
    ]


def test_removed_dependency_is_restored_when_post_switch_health_fails(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="rollback-with-skill")
    second = _built_scenario(tmp_path, version="1.1.0", marker="rollback-without-skill")
    skill = _built_skill(tmp_path, version="1.0.0", marker="rollback-shared")
    store, manager = _manager(tmp_path)
    for built in (first, second, skill):
        store.put(built.archive_bytes)
    initial = _activate(manager, _plan_with_skill(first, skill), idempotency_key="rollback-base")

    with pytest.raises(ActivationError, match="health check failed"):
        _activate(manager,
            _plan(second),
            idempotency_key="rollback-remove",
            health_check=lambda _lock: False,
        )

    assert manager.load_lock() == initial.workspace_lock
    assert (tmp_path / "workspace" / "skills" / "shopping" / "handler.py").is_file()


def test_workspace_lock_compare_and_switch_preserves_newer_observed_lock(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="cas-one")
    second = _built_scenario(tmp_path, version="1.1.0", marker="cas-two")
    store, manager = _manager(tmp_path)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    initial = _activate(manager, _plan(first), idempotency_key="cas-base")
    current = initial.workspace_lock
    foreign = WorkspaceLock(
        lock_revision=current.lock_revision + 1,
        previous_lock_revision=current.lock_revision,
        updated_at="2026-07-26T00:00:00Z",
        slots=current.slots,
        components=current.components,
        bindings=current.bindings,
    )

    def inject_foreign_writer(phase: str) -> None:
        if phase == "switch-lock":
            manager._write_lock(foreign)

    with pytest.raises(ActivationConflictError, match="changed after activation planning"):
        _activate(manager,
            _plan(second),
            idempotency_key="cas-conflict",
            phase_hook=inject_foreign_writer,
        )

    assert manager.load_lock() == foreign
    assert json.loads(
        (tmp_path / "workspace" / "scenarios" / "recipes" / "webui.json").read_text(
            encoding="utf-8"
        )
    ) == {"marker": "cas-one"}


def test_workspace_writer_lease_serializes_two_activations(tmp_path: Path, monkeypatch) -> None:
    from adaos.services.artifact_pipeline import activation

    first = _built_scenario(tmp_path, version="1.0.0", marker="lease-one")
    second = _built_scenario(tmp_path, version="1.1.0", marker="lease-two")
    store, first_manager = _manager(tmp_path)
    second_manager = WorkspaceActivationManager(
        workspace_root=tmp_path / "workspace",
        package_store=store,
        state_root=tmp_path / "state",
    )
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    first_inside = threading.Event()
    release_first = threading.Event()
    second_waiting = threading.Event()
    second_inside = threading.Event()
    errors: list[BaseException] = []

    def hold_first(phase: str) -> None:
        if phase == "fetch":
            first_inside.set()
            if not release_first.wait(timeout=30):
                raise TimeoutError("test did not release first activation")

    def run_first() -> None:
        try:
            _activate(first_manager,
                _plan(first),
                idempotency_key="lease-first",
                phase_hook=hold_first,
            )
        except BaseException as exc:  # pragma: no cover - assertion reports the exception
            errors.append(exc)

    def run_second() -> None:
        try:
            _activate(second_manager, _plan(second), idempotency_key="lease-second")
        except BaseException as exc:  # pragma: no cover - assertion reports the exception
            errors.append(exc)

    first_thread = threading.Thread(target=run_first)
    second_thread = threading.Thread(target=run_second)
    real_lock = activation.mutation_lock

    @contextmanager
    def observed_lock(path, **kwargs):
        second_writer = threading.current_thread() is second_thread and path == second_manager.writer_lock_path
        if second_writer:
            second_waiting.set()
        with real_lock(path, **kwargs):
            if second_writer:
                second_inside.set()
            yield

    monkeypatch.setattr(activation, "mutation_lock", observed_lock)
    first_thread.start()
    try:
        assert first_inside.wait(timeout=30)
        second_thread.start()
        assert second_waiting.wait(timeout=30)
        # Observe an actual contended acquisition, not merely a live thread.
        assert not second_inside.wait(timeout=0.1)
        assert not second_manager.operation_path(
            second_manager.operation_id("lease-second")
        ).exists()
    finally:
        release_first.set()
        # Completing durable filesystem work is not a five-second product SLA.
        # Always drain workers before pytest removes their temporary Workspace.
        first_thread.join(timeout=30)
        if second_thread.ident is not None:
            second_thread.join(timeout=30)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert errors == []
    assert second_inside.is_set()
    final = second_manager.load_lock()
    assert final is not None
    assert final.lock_revision == 2
    assert final.slots[0].release == "recipes@1.1.0"


@pytest.mark.parametrize("failed_phase", ACTIVATION_PHASES)
def test_failure_at_each_activation_phase_leaves_no_partial_first_install(
    tmp_path: Path,
    failed_phase: str,
) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker=failed_phase)
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)

    def fail(phase: str) -> None:
        if phase == failed_phase:
            raise RuntimeError(f"interrupt at {phase}")

    with pytest.raises(ActivationError, match=f"interrupt at {failed_phase}"):
        _activate(manager,
            _plan(built),
            idempotency_key=f"failure-{failed_phase}",
            phase_hook=fail,
        )

    assert manager.load_lock() is None
    assert not (tmp_path / "workspace" / "scenarios" / "recipes").exists()


def test_activation_fetches_missing_package_once_and_verifies_reference(tmp_path: Path) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="fetch")
    store, manager = _manager(tmp_path)
    fetched: list[str] = []

    result = _activate(manager,
        _plan(built),
        idempotency_key="fetch-install",
        fetch_package=lambda ref: fetched.append(ref.digest) or built.archive_bytes,
    )

    assert result.status == "completed"
    assert fetched == [built.ref.digest]
    assert store.has(built.ref.digest)


def test_cached_activation_verifies_and_extracts_each_package_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="single-pass")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)

    import adaos.services.artifact_pipeline.packages as package_module

    original = package_module._verify_artifact_package
    calls: list[str | None] = []

    def counted(data, *, expected_digest=None, limits=None, extract_to=None):
        calls.append(expected_digest)
        return original(
            data,
            expected_digest=expected_digest,
            limits=limits,
            extract_to=extract_to,
        )

    monkeypatch.setattr(package_module, "_verify_artifact_package", counted)

    result = _activate(manager, _plan(built), idempotency_key="single-pass")

    assert result.status == "completed"
    assert calls == [built.ref.digest]
    operation = json.loads(
        manager.operation_path(result.operation_id).read_text(encoding="utf-8")
    )
    verification = operation["package_verification"]
    assert verification["status"] == "completed"
    assert verification["mode"] == "verify_and_extract_once"
    assert verification["packages"][0]["package"] == "scenario:recipes"
    assert verification["packages"][0]["digest"] == built.ref.digest
    assert verification["packages"][0]["file_count"] == 2
    assert verification["packages"][0]["uncompressed_bytes"] > 0


def test_introduced_permissions_require_an_explicit_approval(tmp_path: Path) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="permission")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)
    plan = _plan(built, permissions=("shopping.read",))

    with pytest.raises(ActivationError, match="no explicit permission decision"):
        _activate(manager, plan, idempotency_key="permission-denied-by-default")

    result = _activate(manager,
        plan,
        idempotency_key="permission-approved",
        permission_decision={"approved": True, "actor": "user:test"},
    )

    assert result.status == "completed"
    operation = json.loads(manager.operation_path(result.operation_id).read_text(encoding="utf-8"))
    assert operation["permission_plan"]["introduced"] == ["shopping.read"]
    assert operation["permission_decision"] == {"approved": True, "actor": "user:test"}


def test_irreversible_migration_is_rejected_before_staging(tmp_path: Path) -> None:
    built = _built_scenario(tmp_path, version="2.0.0", marker="irreversible")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)
    migration = {
        "id": "recipes-schema-1-to-2",
        "from_schema": 1,
        "to_schema": 2,
        "rollback": {"supported": False},
    }

    with pytest.raises(ActivationError, match="deferred attended workflow"):
        _activate(manager,
            _plan(built, migrations=(migration,)),
            idempotency_key="irreversible-migration",
        )

    assert manager.load_lock() is None
    assert not (tmp_path / "workspace" / "scenarios" / "recipes").exists()


def test_reversible_migration_executes_once_and_rolls_back_after_health_failure(tmp_path: Path) -> None:
    first = _built_scenario(tmp_path, version="1.0.0", marker="migration-old")
    second = _built_scenario(tmp_path, version="1.1.0", marker="migration-new")
    store, manager = _manager(tmp_path)
    store.put(first.archive_bytes)
    store.put(second.archive_bytes)
    initial = _activate(manager, _plan(first), idempotency_key="migration-initial")
    migration = {
        "id": "recipes-schema-1-to-2",
        "from_schema": 1,
        "to_schema": 2,
        "rollback": {"supported": True, "procedure_ref": "migration/2-to-1"},
    }
    executions: list[dict] = []
    rollbacks: list[dict] = []
    reloads: list[str] = []

    with pytest.raises(ActivationError, match="health check failed"):
        _activate(manager,
            _plan(second, migrations=(migration,)),
            idempotency_key="migration-health-failure",
            migration_executor=lambda request: executions.append(dict(request))
            or {"status": "completed", "checkpoint": "snapshot:recipes-before-v2"},
            migration_rollback=lambda request: rollbacks.append(dict(request))
            or {"status": "rolled_back", "checkpoint": "snapshot:recipes-before-v2"},
            reload_runtime=lambda lock: reloads.append(lock.to_dict()["lock_digest"]),
            health_check=lambda _lock: False,
        )

    assert len(executions) == 1
    assert len(rollbacks) == 1
    assert manager.load_lock() == initial.workspace_lock
    assert reloads[-1] == initial.workspace_lock.to_dict()["lock_digest"]
    target = tmp_path / "workspace" / "scenarios" / "recipes" / "webui.json"
    assert json.loads(target.read_text(encoding="utf-8")) == {"marker": "migration-old"}


def test_unknown_migration_result_is_not_replayed_and_requires_reconciliation(tmp_path: Path) -> None:
    built = _built_scenario(tmp_path, version="2.0.0", marker="migration-uncertain")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)
    migration = {
        "id": "recipes-schema-1-to-2",
        "from_schema": 1,
        "to_schema": 2,
        "rollback": {"supported": True, "procedure_ref": "migration/2-to-1"},
    }
    executions: list[str] = []

    def timeout_after_dispatch(request: dict) -> dict:
        executions.append(request["operation_id"])
        raise TimeoutError("migration outcome unavailable")

    with pytest.raises(ActivationError, match="migration outcome unavailable"):
        _activate(manager,
            _plan(built, migrations=(migration,)),
            idempotency_key="migration-uncertain",
            migration_executor=timeout_after_dispatch,
            migration_rollback=lambda _request: {"status": "rolled_back"},
        )

    assert len(executions) == 1
    with pytest.raises(ActivationReplayBlocked, match="explicitly new idempotency key"):
        _activate(manager,
            _plan(built, migrations=(migration,)),
            idempotency_key="migration-uncertain",
            migration_executor=timeout_after_dispatch,
            migration_rollback=lambda _request: {"status": "rolled_back"},
        )
    operation_id = manager.operation_id("migration-uncertain")
    with pytest.raises(ActivationReplayBlocked, match="one-shot reconciliation"):
        manager.recover_interrupted(operation_id)

    reconciliations: list[str] = []
    recovered = manager.recover_interrupted(
        operation_id,
        migration_reconciler=lambda operation: reconciliations.append(operation["operation_id"])
        or {"status": "rolled_back", "evidence": "migration-log:42"},
    )

    assert recovered["status"] == "recovered"
    assert reconciliations == [operation_id]
    assert manager.load_lock() is None


def test_explicit_recovery_rolls_back_interrupted_journal_without_replaying(tmp_path: Path) -> None:
    built = _built_scenario(tmp_path, version="1.0.0", marker="recovery")
    store, manager = _manager(tmp_path)
    store.put(built.archive_bytes)
    operation_id = manager.operation_id("interrupted")
    operation_path = manager.operation_path(operation_id)
    operation_path.parent.mkdir(parents=True)
    operation_path.write_text(
        json.dumps(
            {
                "schema": "adaos.artifact.activation_operation.v1",
                "operation_id": operation_id,
                "idempotency_key": "interrupted",
                "release_digest": _plan(built).release.release_digest,
                "status": "running",
                "phase": "stage",
                "previous_lock": None,
                "moves": [],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ActivationReplayBlocked):
        _activate(manager, _plan(built), idempotency_key="interrupted")

    recovered = manager.recover_interrupted(operation_id)
    assert recovered["status"] == "recovered"
    assert manager.load_lock() is None
