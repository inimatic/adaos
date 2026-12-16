from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from adaos.domain.artifact_release import (
    ArtifactPackageRef,
    ArtifactSourceRef,
    ProjectRelease,
    ResolvedDependency,
)
from adaos.domain.project_deployment import ComponentActivation, NodeInventoryRecord
from adaos.services.applications.deployment_executor import (
    ApplicationDataSnapshotStore,
    ApplicationDeploymentExecutor,
)
from adaos.services.artifact_pipeline.releases import ReleasePlan
from adaos.services.artifact_pipeline.packages import build_artifact_package
from adaos.services.project_deployment import (
    ProjectDeploymentExecutionError,
    ProjectDeploymentRuntime,
    ProjectDeploymentStore,
)
from adaos.services.project_deployment.activation_observation import ActivationObservationIndex


SOURCE = ArtifactSourceRef(
    forge="github",
    repository="inimatic/app",
    revision="0123456789abcdef0123456789abcdef01234567",
    path_scope=("scenarios/app/",),
)


def _release(version: str, character: str) -> ReleasePlan:
    digest = "sha256:" + character * 64
    package = ArtifactPackageRef(
        kind="scenario",
        artifact_id="app",
        version=version,
        digest=digest,
        manifest_digest="sha256:" + "f" * 64,
        source_ref=SOURCE,
    )
    release = ProjectRelease(
        project_id="app",
        version=version,
        source_ref=SOURCE,
        components=(package,),
        validation_evidence=({"status": "passed"},),
    ).seal()
    return ReleasePlan(
        release=release, packages=(package,), bindings=(), reverse_consumers={}
    )


def _multi_release(version: str, character: str) -> ReleasePlan:
    scenario = ArtifactPackageRef(
        kind="scenario",
        artifact_id="app",
        version=version,
        digest="sha256:" + character * 64,
        manifest_digest="sha256:" + "f" * 64,
        source_ref=SOURCE,
    )
    worker = ArtifactPackageRef(
        kind="skill",
        artifact_id="app_worker",
        version=version,
        digest="sha256:" + "d" * 64,
        manifest_digest="sha256:" + "e" * 64,
        source_ref=SOURCE,
    )
    release = ProjectRelease(
        project_id="app",
        version=version,
        source_ref=SOURCE,
        components=(scenario, worker),
        validation_evidence=({"status": "passed"},),
    ).seal()
    return ReleasePlan(
        release=release,
        packages=(scenario, worker),
        bindings=(),
        reverse_consumers={},
    )


def _release_with_shared_dependency() -> ReleasePlan:
    scenario = ArtifactPackageRef(
        kind="scenario",
        artifact_id="app",
        version="1.0.0",
        digest="sha256:" + "a" * 64,
        manifest_digest="sha256:" + "f" * 64,
        source_ref=SOURCE,
    )
    provider = ArtifactPackageRef(
        kind="skill",
        artifact_id="shared_mail_provider",
        version="1.0.0",
        digest="sha256:" + "c" * 64,
        manifest_digest="sha256:" + "e" * 64,
        source_ref=SOURCE,
    )
    release = ProjectRelease(
        project_id="app",
        version="1.0.0",
        source_ref=SOURCE,
        components=(scenario,),
        resolved_dependencies=(
            ResolvedDependency(
                kind="skill",
                artifact_id="shared_mail_provider",
                version="1.0.0",
                package_digest=provider.digest,
                version_spec="^1",
            ),
        ),
        validation_evidence=({"status": "passed"},),
    ).seal()
    return ReleasePlan(
        release=release,
        packages=(scenario, provider),
        bindings=(),
        reverse_consumers={"skill:shared_mail_provider": ("scenario:app",)},
    )


class Releases:
    def __init__(self, *plans: ReleasePlan) -> None:
        self.plans = {str(plan.release.release_digest): plan for plan in plans}

    def get_release(self, project_id: str, release_digest: str) -> ReleasePlan:
        assert project_id == "app"
        return self.plans[release_digest]


class Inventory:
    def list_nodes(self, subnet_id: str):
        return (
            NodeInventoryRecord(
                node_id="node-local",
                subnet_id=subnet_id,
                trust_state="trusted",
                online=True,
                architecture="x86_64",
                runtime_version="1.0.0",
                capabilities=("project.activate",),
                protocols={},
                labels={},
                capacity={},
                endpoints=(),
                observed_at="2026-09-05T12:00:00+00:00",
                revision=1,
            ),
        )


class Adapter:
    def __init__(self) -> None:
        self.fail_health = False
        self.calls: list[tuple[str, str]] = []

    def execute_phase(self, **kwargs: Any) -> Mapping[str, Any]:
        self.calls.append((kwargs["change"].component_ref, kwargs["phase"]))
        if kwargs["phase"] == "health" and self.fail_health:
            raise ProjectDeploymentExecutionError("health check failed")
        if kwargs["phase"] == "health":
            return {"ready": True}
        return {"ok": True}


class RemovalObservationRuntime(ProjectDeploymentRuntime):
    def remove(self, activation_id: str, **kwargs: Any):
        class Result:
            uncertain = False
            state = "succeeded"

            def to_dict(self) -> dict[str, Any]:
                return {"activation_id": activation_id, "state": self.state}

        return Result()


def _plan(
    kind: str,
    release: ReleasePlan,
    *,
    source_digest: str | None = None,
    data_policy: str = "retain",
) -> dict[str, Any]:
    return {
        "schema": "adaos.application.operation_plan.v1",
        "application_id": "app_test",
        "legacy_project_id": "app",
        "actor_ref": "user:owner",
        "subnet_ref": "subnet:home",
        "idempotency_key": f"{kind}-1",
        "kind": kind,
        "release_digest": str(release.release.release_digest),
        "components": [
            {
                "component_ref": "scenario:app",
                "package_digest": release.packages[0].digest,
                "lifecycle": "bound",
            }
        ],
        "data_policy": data_policy,
        "snapshot": {
            "required": kind == "update",
            "source_release_digest": source_digest,
            "consistency_boundary": "artifact_activation_transaction"
            if kind == "update"
            else None,
        },
    }


def test_executor_runs_install_update_remove_through_project_deployment(
    tmp_path: Path,
) -> None:
    first = _release("1.0.0", "a")
    second = _release("1.1.0", "b")
    adapter = Adapter()
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(first, second),
        inventory=Inventory(),
        adapter=adapter,
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)

    installed = executor(_plan("install", first))
    assert installed["status"] == "active"

    data_root = executor.snapshots.data_root / "app_test"
    data_root.mkdir(parents=True)
    (data_root / "state.json").write_text('{"version": 1}', encoding="utf-8")
    updated = executor(
        _plan("update", second, source_digest=str(first.release.release_digest))
    )
    assert updated["status"] == "active"
    assert updated["snapshot_receipt"]["file_count"] == 1

    removed = executor(_plan("remove", second, data_policy="snapshot_then_delete"))
    assert removed["status"] == "removed"
    assert removed["snapshot_receipt"]["file_count"] == 1
    assert not data_root.exists()
    assert (
        runtime.store.get_deployment("application-deployment:app_test").status
        == "removed"
    )


def test_application_release_update_reuses_exact_component_package(
    tmp_path: Path,
) -> None:
    first = _release("1.0.0", "a")
    reused_package = first.packages[0]
    second_release = ProjectRelease(
        project_id="app",
        version="1.0.1",
        source_ref=SOURCE,
        components=(reused_package,),
        validation_evidence=({"status": "passed", "revision": 2},),
    ).seal()
    second = ReleasePlan(
        release=second_release,
        packages=(reused_package,),
        bindings=(),
        reverse_consumers={},
    )
    adapter = Adapter()
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(first, second),
        inventory=Inventory(),
        adapter=adapter,
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)

    executor(_plan("install", first))
    adapter.calls.clear()
    updated = executor(
        _plan("update", second, source_digest=str(first.release.release_digest))
    )

    assert updated["status"] == "active"
    change = updated["deployment_plan"]["changes"][0]
    assert change["action"] == "noop"
    assert change["phases"] == ["observe"]
    assert adapter.calls == [("scenario:app", "observe")]
    operation_id = updated["deployment_operation"]["operation_id"]
    history = runtime.store._operation_root(operation_id) / "history"
    # accepted -> running -> one completed component -> succeeded.  A transient
    # component/phase-running marker and a separate noop receipt checkpoint must
    # not rewrite the full aggregate.
    assert len(list(history.glob("*.json"))) == 4


def test_executor_removes_legacy_installation_without_project_deployment(
    tmp_path: Path,
) -> None:
    release = _release("1.0.0", "a")
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(release),
        inventory=Inventory(),
        adapter=Adapter(),
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)

    removed = executor(_plan("remove", release, data_policy="retain"))

    assert removed == {
        "ok": True,
        "status": "removed",
        "deployment": None,
        "deployment_operations": [],
        "snapshot_receipt": None,
        "compatibility_removal": "installation_without_project_deployment",
    }
    with pytest.raises(FileNotFoundError):
        runtime.store.get_deployment("application-deployment:app_test")


def test_executor_refuses_unadmitted_cbs_before_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _release("1.0.0", "a")
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(release),
        inventory=Inventory(),
        adapter=Adapter(),
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)
    monkeypatch.setattr(
        executor,
        "_native_cbs_admission",
        lambda _plan: {
            "schema": "adaos.application.cbs_admission.v1",
            "status": "unresolved",
        },
    )

    result = executor(_plan("install", release))

    assert result["status"] == "failed"
    assert result["reason"] == "native_cbs_admission_required"
    with pytest.raises(FileNotFoundError):
        runtime.store.get_deployment("application-deployment:app_test")


def test_executor_compensates_deployment_when_native_cbs_lock_is_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _release("1.0.0", "a")
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(release),
        inventory=Inventory(),
        adapter=Adapter(),
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)
    monkeypatch.setattr(
        executor,
        "_native_cbs_admission",
        lambda _plan: {
            "schema": "adaos.application.cbs_admission.v1",
            "status": "admitted",
            "application_ref": "application:app_test",
        },
    )

    result = executor(_plan("install", release))

    assert result["status"] == "failed"
    assert result["reason"] == "native_cbs_workspace_activation_failed"
    assert result["deployment_compensation"]["state"] == "succeeded"
    assert (
        runtime.store.get_deployment("application-deployment:app_test").status
        == "removed"
    )


def test_executor_prefetches_and_verifies_package_for_planning_evidence(
    tmp_path: Path,
) -> None:
    source = tmp_path / "provider"
    source.mkdir()
    (source / "skill.yaml").write_text(
        "name: shared_mail_provider\nversion: 2.0.0\n", encoding="utf-8"
    )
    built = build_artifact_package(source, kind="skill", source_ref=SOURCE)

    class _Releases:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch_package(self, package: ArtifactPackageRef) -> bytes:
            self.calls.append(package.digest)
            return built.archive_bytes

    releases = _Releases()
    executor = ApplicationDeploymentExecutor(
        runtime=SimpleNamespace(releases=releases), state_dir=tmp_path
    )

    executor.ensure_verified_package(built.ref)
    executor.ensure_verified_package(built.ref)

    assert releases.calls == [built.ref.digest]
    assert executor.package_store.verify(built.ref.digest).ref == built.ref


def test_executor_refreshes_legacy_admission_before_workspace_reconciliation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import adaos.services.applications.cbs as cbs_module
    import adaos.services.applications.cbs_admission as admission_module

    release = _release("1.0.0", "a")
    source = {"application_ref": "application:app_test"}
    legacy = {
        "schema": "adaos.application.cbs_admission.v1",
        "application_ref": "application:app_test",
        "status": "admitted",
    }
    refreshed = {
        **legacy,
        "binding_instance_records": [{"binding_instance_ref": "binding:test"}],
    }
    admissions = SimpleNamespace(
        find_by_project_release=lambda *_args, **_kwargs: legacy,
        admit=lambda **kwargs: (admit_calls.append(kwargs) or refreshed),
    )
    admit_calls: list[dict[str, Any]] = []

    monkeypatch.setattr(
        cbs_module,
        "ApplicationCBSService",
        lambda _state_dir: SimpleNamespace(
            inspect_requirement_source=lambda *_args, **_kwargs: source
        ),
    )
    monkeypatch.setattr(
        admission_module,
        "NativeApplicationCBSAdmissionService",
        lambda _state_dir: admissions,
    )
    executor = ApplicationDeploymentExecutor(
        runtime=SimpleNamespace(releases=Releases(release)),
        state_dir=tmp_path,
    )
    monkeypatch.setattr(executor, "ensure_verified_package", lambda _package: None)

    result = executor._native_cbs_admission(_plan("update", release))

    assert result == refreshed
    assert len(admit_calls) == 1
    assert admit_calls[0]["application_ref"] == "application:app_test"
    assert admit_calls[0]["workspace_ref"] == "workspace:home"


@pytest.mark.parametrize("status_code,error_code", [(404, "release_not_found"), (503, "registry_unavailable")])
def test_registry_failure_during_admission_has_no_deployment_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_code: int, error_code: str
) -> None:
    import adaos.services.applications.cbs as cbs_module
    import adaos.services.applications.cbs_admission as admission_module
    from adaos.services.root.client import RootHttpError

    release = _release("1.0.0", "a")
    source = {"application_ref": "application:app_test"}
    monkeypatch.setattr(cbs_module, "ApplicationCBSService", lambda _state: SimpleNamespace(
        inspect_requirement_source=lambda *_args, **_kwargs: source))
    monkeypatch.setattr(admission_module, "NativeApplicationCBSAdmissionService", lambda _state: SimpleNamespace(
        find_by_project_release=lambda *_args, **_kwargs: None))

    class UnavailableReleases:
        def get_release(self, *_args):
            raise RootHttpError("errors." + error_code, status_code=status_code, error_code=error_code)

    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path), releases=UnavailableReleases(),
        inventory=Inventory(), adapter=Adapter(), local_node_id="node-local")
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)

    result = executor(_plan("install", release))

    assert result["status"] == "failed"
    assert result["reason"] == "native_cbs_admission_required"
    assert result["cbs_admission"]["error_type"] == "RootHttpError"
    assert result["cbs_admission"]["message"] == "errors." + error_code
    with pytest.raises(FileNotFoundError):
        runtime.store.get_deployment("application-deployment:app_test")
    assert not tuple((runtime.store.root / "operations").glob("*/current.json"))


def test_executor_materializes_resolved_dependency_from_exact_release_closure(
    tmp_path: Path,
) -> None:
    release = _release_with_shared_dependency()
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(release),
        inventory=Inventory(),
        adapter=Adapter(),
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)
    plan = _plan("install", release)
    plan["components"].append(
        {
            "component_ref": "skill:shared_mail_provider",
            "package_digest": release.packages[1].digest,
            "lifecycle": "shared",
            "materialization": "activate",
        }
    )

    installed = executor(plan)

    assert installed["status"] == "active"
    activations, cursor = runtime.store.list_activations(
        deployment_id="application-deployment:app_test",
        limit=20,
    )
    assert cursor is None
    assert {
        (item.component_ref, item.package_digest, item.status)
        for item in activations
    } == {
        ("scenario:app", release.packages[0].digest, "active"),
        ("skill:shared_mail_provider", release.packages[1].digest, "active"),
    }


def test_executor_retains_shared_dependency_until_last_application_reference(
    tmp_path: Path,
) -> None:
    release = _release_with_shared_dependency()
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(release),
        inventory=Inventory(),
        adapter=Adapter(),
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)
    publisher_plan = _plan("install", release)
    publisher_plan["application_id"] = "provider_publisher"
    publisher_plan["idempotency_key"] = "publisher-install"
    publisher_plan["components"].append(
        {
            "component_ref": "skill:shared_mail_provider",
            "package_digest": release.packages[1].digest,
            "lifecycle": "shared",
            "materialization": "activate",
        }
    )
    assert executor(publisher_plan)["status"] == "active"

    publisher_remove = {
        **publisher_plan,
        "kind": "remove",
        "idempotency_key": "publisher-remove",
        "removal": {
            "components": [
                {
                    "component_ref": "scenario:app",
                    "package_digest": release.packages[0].digest,
                    "remove_package": True,
                },
                {
                    "component_ref": "skill:shared_mail_provider",
                    "package_digest": release.packages[1].digest,
                    "remove_package": False,
                },
            ]
        },
    }
    assert executor(publisher_remove)["status"] == "removed"
    retained = next(
        item
        for item in runtime.store.list_activations(limit=20)[0]
        if item.component_ref == "skill:shared_mail_provider"
    )
    assert retained.status == "active"

    consumer_plan = _plan("install", release)
    consumer_plan["application_id"] = "provider_consumer"
    consumer_plan["idempotency_key"] = "consumer-install"
    consumer_plan["components"].append(
        {
            "component_ref": "skill:shared_mail_provider",
            "package_digest": release.packages[1].digest,
            "lifecycle": "shared",
            "materialization": "reuse",
        }
    )
    assert executor(consumer_plan)["status"] == "active"
    consumer_remove = {
        **consumer_plan,
        "kind": "remove",
        "idempotency_key": "consumer-remove",
        "removal": {
            "components": [
                {
                    "component_ref": "scenario:app",
                    "package_digest": release.packages[0].digest,
                    "remove_package": True,
                },
                {
                    "component_ref": "skill:shared_mail_provider",
                    "package_digest": release.packages[1].digest,
                    "remove_package": True,
                },
            ]
        },
    }

    assert executor(consumer_remove)["status"] == "removed"
    assert runtime.store.get_activation(retained.activation_id).status == "removed"


def test_executor_applies_reviewed_component_relocation_and_uninstall(
    tmp_path: Path,
) -> None:
    release = _multi_release("1.0.0", "a")
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(release),
        inventory=Inventory(),
        adapter=Adapter(),
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)
    install_plan = _plan("install", release)
    install_plan["components"] = [
        {
            "component_ref": f"{package.kind}:{package.artifact_id}",
            "package_digest": package.digest,
            "lifecycle": "bound",
        }
        for package in release.packages
    ]
    assert executor(install_plan)["status"] == "active"
    assert executor.deployment_snapshot("app_test")["revision"] == 1

    relocation = {
        **install_plan,
        "kind": "relocate_component",
        "expected_revision": 1,
        "idempotency_key": "relocate-1",
        "placement_change": {
            "component_ref": "skill:app_worker",
            "target_node_id": "node-local",
            "effect": "relocate",
        },
    }
    assert executor(relocation)["status"] == "active"
    relocated = runtime.store.get_deployment("application-deployment:app_test")
    worker = next(
        item
        for item in relocated.placements
        if item.component_ref == "skill:app_worker"
    )
    assert worker.mode == "selected_nodes"
    assert worker.selected_node_ids == ("node-local",)

    removal = {
        **install_plan,
        "kind": "remove_component",
        "expected_revision": 2,
        "idempotency_key": "remove-component-2",
        "placement_change": {
            "component_ref": "skill:app_worker",
            "target_node_id": None,
            "effect": "uninstall",
        },
    }
    removed = executor(removal)
    assert not removed.get("warnings"), removed.get("warnings")
    assert removed["status"] == "active", removed
    desired = runtime.store.get_deployment("application-deployment:app_test")
    assert desired.revision == 3
    assert {item.component_ref: item.mode for item in desired.placements} == {
        "scenario:app": "singleton",
        "skill:app_worker": "disabled",
    }
    options = executor.placement_options(
        "app_test",
        "skill:app_worker",
        limit=10,
    )
    assert options["desired_revision"] == 3
    assert options["candidates"][0]["node_id"] == "node-local"

    component_install = {
        **install_plan,
        "kind": "install_component",
        "expected_revision": 3,
        "idempotency_key": "install-component-3",
        "placement_change": {
            "component_ref": "skill:app_worker",
            "target_node_id": "node-local",
            "effect": "install",
        },
    }
    assert executor(component_install)["status"] == "active"
    reinstalled = runtime.store.get_deployment("application-deployment:app_test")
    worker = next(
        item
        for item in reinstalled.placements
        if item.component_ref == "skill:app_worker"
    )
    assert reinstalled.revision == 4
    assert worker.mode == "selected_nodes"
    assert worker.selected_node_ids == ("node-local",)


def test_failed_update_restores_data_and_previous_desired_release(
    tmp_path: Path,
) -> None:
    first = _release("1.0.0", "a")
    second = _release("1.1.0", "b")
    adapter = Adapter()
    runtime = ProjectDeploymentRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(first, second),
        inventory=Inventory(),
        adapter=adapter,
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)
    assert executor(_plan("install", first))["ok"] is True
    data_root = executor.snapshots.data_root / "app_test"
    data_root.mkdir(parents=True)
    (data_root / "state.txt").write_text("before", encoding="utf-8")
    adapter.fail_health = True

    failed = executor(
        _plan("update", second, source_digest=str(first.release.release_digest))
    )

    assert failed["status"] == "failed"
    assert failed["restore_receipt"]["status"] == "restored"
    assert (data_root / "state.txt").read_text(encoding="utf-8") == "before"
    assert (
        runtime.store.get_deployment("application-deployment:app_test").release_digest
        == first.release.release_digest
    )


def test_snapshot_store_rejects_symlinked_data(tmp_path: Path) -> None:
    store = ApplicationDataSnapshotStore(tmp_path)
    data = store.data_root / "app_test"
    data.mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("outside", encoding="utf-8")
    try:
        (data / "link.txt").symlink_to(target)
    except OSError:
        return
    try:
        store.create(
            "app_test",
            source_release_digest="sha256:" + "a" * 64,
            consistency_boundary="test",
        )
    except RuntimeError as exc:
        assert "symbolic" in str(exc)
    else:
        raise AssertionError("snapshot accepted a symbolic link")


@pytest.mark.parametrize("prepared", [False, True])
def test_remove_observes_owned_and_exact_shared_activations(tmp_path: Path, monkeypatch, prepared) -> None:
    release = _release("1.0.0", "a")
    runtime = RemovalObservationRuntime(
        store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(release),
        inventory=Inventory(),
        adapter=Adapter(),
        local_node_id="node-local",
    )
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path)
    assert executor(_plan("install", release))["status"] == "active"
    for index in range(1, 75):
        runtime.store.put_activation(
            ComponentActivation(
                activation_id=f"activation-{index:03d}",
                deployment_id="application-deployment:app_test",
                component_ref=f"scenario:stale_{index}",
                node_id="node-local",
                release_digest=str(release.release.release_digest),
                package_digest=f"sha256:{index:064x}",
                generation=1,
                status="active",
                created_at="2026-09-05T12:00:00+00:00",
                updated_at="2026-09-05T12:00:00+00:00",
            )
        )

    package = release.packages[0]
    original = runtime.store.get_deployment("application-deployment:app_test")
    ids = {"matching": package.digest, "different": "sha256:" + "b" * 64}
    for label, digest in ids.items():
        runtime.store.put_activation(ComponentActivation(
            activation_id=f"retired-{label}", deployment_id=f"application-deployment:retired-{label}",
            component_ref="scenario:app", node_id="node-local", release_digest=original.release_digest,
            package_digest=digest, generation=1, status="active",
            created_at="2026-09-05T12:00:00+00:00", updated_at="2026-09-05T12:00:00+00:00",
        ))
    if prepared:
        assert ActivationObservationIndex(runtime.store).rebuild()["status"] == "ready"

    passes, reads = [], []
    read = runtime.store.iter_authoritative_activations
    get = runtime.store.get_activation

    def observe():
        passes.append(True)
        yield from read()

    def get_exact(identity):
        reads.append(identity)
        return get(identity)

    monkeypatch.setattr(runtime.store, "iter_authoritative_activations", observe)
    monkeypatch.setattr(runtime.store, "get_activation", get_exact)
    monkeypatch.setattr(runtime, "inspect", lambda *_args, **_kwargs: pytest.fail("removal requested an inspect page"))
    plan = _plan("remove", release)
    plan["removal"] = {"components": [{
        "component_ref": "scenario:app", "package_digest": package.digest, "remove_package": True,
    }]}
    removed = executor(plan)

    assert removed["status"] == "removed"
    assert passes == ([] if prepared else [True])
    outcomes = [operation["activation_id"] for operation in removed["deployment_operations"]]
    assert len(outcomes) == 76 and outcomes[-1] == "retired-matching"
    assert "retired-different" not in outcomes
    assert sorted(reads) == (sorted(outcomes) if prepared else [])


def _local_guarded_executor(tmp_path):
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
    from adaos.services.project_deployment import LocalComponentDeploymentAdapter
    from adaos.services.applications.runtime_integrity import assert_managed_skill_activation
    from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock

    store = ContentAddressedPackageStore(tmp_path / "artifact_pipeline/packages")
    plans = []
    for version in ("1.0.0", "1.1.0"):
        source = tmp_path / "sources" / version
        source.mkdir(parents=True)
        (source / "skill.yaml").write_text("name: worker\nversion: " + version + "\n", encoding="utf-8")
        (source / "handler.py").write_text("VERSION = '" + version + "'\n", encoding="utf-8")
        package = build_artifact_package(source, kind="skill", source_ref=SOURCE)
        store.put(package.archive_bytes, expected_digest=package.ref.digest)
        release = ProjectRelease(project_id="app", version=version, source_ref=SOURCE,
            components=(package.ref,), validation_evidence=({"status": "passed"},)).seal()
        plans.append(ReleasePlan(release=release, packages=(package.ref,), bindings=(), reverse_consumers={}))

    workspace = tmp_path / "workspace"
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path, workspace_dir=lambda: workspace))

    class Hooks:
        active = None
        fail_version = None
        fail_activation = None
        calls = []

        def activate(self, **value):
            assert_managed_skill_activation(ctx, value["component_id"], value["package_digest"])
            lock = load_workspace_lock(workspace / ".adaos/workspace.lock.json")
            assert next(p.digest for p in lock.components if p.key == "skill:worker") == value["package_digest"]
            self.active = value["version"]
            self.calls.append(value["version"])
            if self.fail_activation == value["version"]:
                raise RuntimeError("activation acknowledgement lost")
            return {"activated": True}

        def health(self, **value):
            return {"ready": self.active == value["version"] and self.active != self.fail_version}

    hooks = Hooks()
    adapter = LocalComponentDeploymentAdapter(local_node_id="node-local", workspace_root=workspace,
        state_root=tmp_path, package_store=store, fetch_package=lambda p: store.read(p.digest), hooks=hooks)
    from adaos.services.project_deployment.workspace_admission import workspace_admission_warnings

    runtime = ProjectDeploymentRuntime(store=ProjectDeploymentStore(state_dir=tmp_path),
        releases=Releases(*plans), inventory=Inventory(), adapter=adapter, local_node_id="node-local",
        local_admission_policy=lambda plan: workspace_admission_warnings(workspace, plan.changes, "node-local"))
    executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=tmp_path, workspace_root=workspace)

    def plan(kind, index):
        value = _plan(kind, plans[index], source_digest=plans[0].release.release_digest if kind == "update" else None)
        value["components"] = [{"component_ref": "skill:worker", "package_digest": plans[index].packages[0].digest,
            "lifecycle": "bound"}]
        return value

    return executor, hooks, plans, plan


def test_local_reviewed_update_commits_lock_before_managed_runtime_hook(tmp_path):
    executor, hooks, plans, plan = _local_guarded_executor(tmp_path)
    installed = executor(plan("install", 0))
    assert installed["status"] == "active", installed
    updated = executor(plan("update", 1))
    assert updated["status"] == "active", updated
    assert updated["workspace_activation"]["status"] == "completed"
    assert hooks.active == "1.1.0"
    assert hooks.calls == ["1.0.0", "1.1.0"]


def test_local_reviewed_update_rolls_back_if_the_new_workspace_plan_is_blocked(tmp_path):
    from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock

    executor, hooks, plans, plan = _local_guarded_executor(tmp_path)
    assert executor(plan("install", 0))["status"] == "active"
    lock_path = executor.workspace_root / ".adaos/workspace.lock.json"
    old_lock = load_workspace_lock(lock_path).to_dict()
    target_digest = plans[1].release.release_digest
    original_policy = executor.runtime.local_admission_policy

    def reject_new_plan(deployment):
        if deployment.release_digest == target_digest:
            assert load_workspace_lock(lock_path).slots[0].release_digest == target_digest
            return ("blocked:skill:worker:stand_policy",)
        return original_policy(deployment)

    executor.runtime.local_admission_policy = reject_new_plan
    result = executor(plan("update", 1))
    assert result["status"] == "failed"
    assert "blocked:skill:worker:stand_policy" in result["message"]
    assert load_workspace_lock(lock_path).to_dict() == old_lock
    assert hooks.calls == ["1.0.0"]


@pytest.mark.parametrize("observed_catalog", [False, True])
def test_private_release_links_install_beta_then_update_to_stable_on_a_clean_hub(tmp_path, observed_catalog):
    import hashlib
    from datetime import datetime, timedelta, timezone

    from adaos.domain.application import Application, ApplicationRelease
    from adaos.services.applications import ApplicationService, ApplicationStore
    from adaos.services.applications.dashboard import project_application_dashboard
    from adaos.services.applications.lifecycle import workspace_release_kind
    from adaos.services.applications.release_links import ApplicationReleaseLinks
    from adaos.services.project_deployment.default_runtime import CachedReleaseProvider

    publisher_state, guest_state = tmp_path / "publisher", tmp_path / "guest"
    publisher_executor, _, plans, _ = _local_guarded_executor(publisher_state)
    guest = ApplicationService(ApplicationStore(guest_state))
    publisher = ApplicationService(ApplicationStore(publisher_state))
    app = publisher.register(Application(application_id="private-release-example", legacy_project_id="app",
        publisher_ref="subnet:publisher", slug="release-example", display={"title": "Private Release"},
        visibility="public" if observed_catalog else "private",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "skill:worker"},),
        publisher={"publisher_ref": "subnet:publisher", "display_name": "Publisher", "subnet_short_ref": "publisher",
                   "release_key_ref": "subnet-key:release", "release_key_fingerprint": "sha256:" + "a" * 64,
                   "home_zone": "zone-a", "trust_relation": "local"}))
    for stage, plan in zip(("beta", "stable"), plans, strict=True):
        publisher.register_release(ApplicationRelease(app.application_id, app.publisher_ref, plan.release,
            "accepted-" + stage, ({"status": "accepted"},), ("sha256:" + "b" * 64,)))

    class Root:
        verify = True
        cert = None

        def __init__(self):
            self.client = self
            self.entries = {}

        def issue_application_release_link(self, link_id, *, archive, **values):
            entry = (archive, values)
            assert self.entries.setdefault(link_id, entry) == entry
            return {"ok": True, "link_id": link_id, "zone": "zone-a"}

        def redeem_application_release_link(self, link_id, *, token, **_):
            archive, values = self.entries[link_id]
            assert values["token_hash"] == "sha256:" + hashlib.sha256(token.encode()).hexdigest()
            return archive

    root = Root()
    issuer = ApplicationReleaseLinks(publisher, state_dir=publisher_state, release_provider=SimpleNamespace(
        get_release=publisher_executor.runtime.releases.get_release,
        fetch_package=lambda package: publisher_executor.package_store.read(package.digest)), root=root, source_branch="main")
    receiver = ApplicationReleaseLinks(guest, state_dir=guest_state, release_provider=None, root=root, source_branch="main")
    # Reuse the production Workspace adapter on the clean Hub. This hook
    # represents a ready service, and verifies the files installed there.
    class GuestHooks:
        version = None

        def activate(self, **value):
            self.version = value["version"]
            return {"activated": True}

        def health(self, **value):
            return {"ready": self.version == value["version"]}

    from adaos.services.project_deployment import LocalComponentDeploymentAdapter

    guest_hooks = GuestHooks()
    workspace = guest_state / "workspace"
    adapter = LocalComponentDeploymentAdapter(local_node_id="node-local",
        workspace_root=workspace, state_root=guest_state, package_store=receiver.packages,
        fetch_package=lambda package: receiver.packages.read(package.digest), hooks=guest_hooks)
    runtime = ProjectDeploymentRuntime(store=ProjectDeploymentStore(state_dir=guest_state),
        releases=CachedReleaseProvider(receiver.releases, package_store=receiver.packages),
        inventory=Inventory(), adapter=adapter, local_node_id="node-local")
    guest.executor = ApplicationDeploymentExecutor(runtime=runtime, state_dir=guest_state, workspace_root=workspace)
    assert guest.store.list_applications() == ()
    now = datetime.now(timezone.utc)
    if observed_catalog:
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from adaos.services.applications import ApplicationAccessService
        from adaos.services.applications.trusted_metadata import MetadataSigner, TrustedMetadataAuthority, TrustedMetadataError

        stable = publisher.store.get_release(app.application_id, plans[1].release.release_digest)
        publisher.store.set_channel(app.application_id, "stable", stable.release_digest, expected_release_digest=None)
        authority = TrustedMetadataAuthority(tmp_path / "signed-public-catalog", publisher_ref=app.publisher_ref,
            signers={role: MetadataSigner.generate(role) for role in ("root", "targets", "snapshot", "freshness")})
        pin = authority.signers["root"].key_id
        federation = ApplicationRegistryProjection(guest_state).federation
        target = authority.release_target(app, stable, channels=("stable",),
            package_sizes={item.digest: len(publisher_executor.package_store.read(item.digest))
                           for item in plans[1].packages},
            attestation_set_digest="sha256:" + "b" * 64)
        bundle = authority.publish([target], now=now)
        assert federation.import_catalog(pin, bundle, now=now, publisher_ref=app.publisher_ref) == 1
        observed = federation.observe_release(pin, app.application_id, stable.release_digest, now=now)
        assert observed["state"] == "current" and observed["origin_ref"] == app.publisher_ref
        assert guest.store.list_applications() == guest.store.list_installations() == ()
        with pytest.raises(FileNotFoundError):
            guest.plan_operation(app.application_id, "install", release_digest=stable.release_digest,
                actor_ref="user:guest", subnet_ref="subnet:guest", capability="applications.plan",
                idempotency_key="federated-fact-alone", expected_revision=0)
        assert guest.store.list_operations(app.application_id) == ()

        next_time = now + timedelta(minutes=1)
        changed = authority.publish([target], now=next_time)
        with pytest.raises(TrustedMetadataError):
            federation.import_catalog(pin, {**changed, "schema": "unrecognized"}, now=next_time,
                                      publisher_ref=app.publisher_ref)
        unsigned = {**changed, "targets": {**changed["targets"], "signatures": []}}
        with pytest.raises(TrustedMetadataError):
            federation.import_catalog(pin, unsigned, now=next_time, publisher_ref=app.publisher_ref)
        assert federation.import_catalog(pin, changed, now=next_time, publisher_ref=app.publisher_ref) == 1
        with pytest.raises(TrustedMetadataError, match="rollback"):
            federation.import_catalog(pin, bundle, now=next_time, publisher_ref=app.publisher_ref)
        live = federation.observe_release(pin, app.application_id, stable.release_digest, now=next_time)
        expiry = datetime.fromisoformat(live["expires_at"])
        with pytest.raises(TrustedMetadataError, match="stale"):
            federation.import_catalog(pin, changed, now=expiry + timedelta(seconds=1), publisher_ref=app.publisher_ref)
        assert federation.observe_release(pin, app.application_id, stable.release_digest, now=expiry)["state"] == "stale"
        assert guest.store.list_applications() == guest.store.list_installations() == ()

    data = guest.executor.snapshots.data_root / app.application_id / "example.json"
    for stage, plan in zip(("beta", "stable"), plans, strict=True):
        digest = plan.release.release_digest
        if stage == "stable":
            if observed_catalog:
                installation = guest.store.get_installation(app.application_id)
                existing_operations = guest.store.list_operations(app.application_id)
                channel_before = guest.store.read_application_runtime_channel(app.application_id)
                package_presence = [receiver.packages.has(item.digest) for item in plan.packages]
                with pytest.raises(FileNotFoundError):
                    guest.plan_operation(app.application_id, "update", release_digest=digest,
                        actor_ref="user:guest", subnet_ref="subnet:guest", capability="applications.plan",
                        idempotency_key="metadata-alone-update", expected_revision=installation.revision)
                with pytest.raises(FileNotFoundError):
                    ApplicationAccessService(guest).grant_access(app.application_id, release_digest=digest,
                        subject_ref="user:participant", application_roles=("reader",),
                        issuer_ref="user:guest", idempotency_key="metadata-alone-grant")
                assert guest.store.list_application_access_grants(app.application_id) == ()
                assert guest.store.list_operations(app.application_id) == existing_operations
                assert guest.store.get_installation(app.application_id) == installation
                assert guest.store.read_application_runtime_channel(app.application_id) == channel_before
                assert [receiver.packages.has(item.digest) for item in plan.packages] == package_presence
            else:
                publisher.store.set_channel(app.application_id, "stable", digest,
                                            expected_release_digest=plans[0].release.release_digest)
        lifecycle = {"runtime": {"source": "local_trial", "release_digest": digest, "admission": "admitted"},
                     "candidate": {"candidate_id": "accepted-" + stage, "release_digest": digest, "accepted": True}}
        invitation = dict(stage=stage, release_digest=digest, expected_revision=app.revision,
            publisher_ref="subnet:publisher", recipient_ref="subnet:guest", expires_at=(now + timedelta(days=1)).isoformat(),
            idempotency_key="share-" + stage, lifecycle=lifecycle, verify_beta=lambda candidate: candidate == "accepted-beta")
        issued = issuer.issue(app.application_id, **invitation)
        assert issuer.issue(app.application_id, **invitation) == issued
        review = receiver.plan_install(issued["link"], actor_ref="user:guest", subnet_ref="subnet:guest")
        operation = review["operation"]
        assert review["release_digest"] == digest and review["stage"] == stage
        assert guest.store.get_application(app.application_id).visibility == "link"
        assert guest.store.get_application(app.application_id).publisher["trust_relation"] == "unverified"
        assert not guest.store.get_channels(app.application_id)["channels"]
        assert publisher.store.get_application(app.application_id).visibility == app.visibility
        assert receiver.plan_install(issued["link"], actor_ref="user:guest", subnet_ref="subnet:guest")["operation"] == operation
        if observed_catalog and stage == "stable":
            assert guest.store.get_installation(app.application_id) == installation
            assert guest.store.read_application_runtime_channel(app.application_id) == channel_before
        applied = guest.apply_operation(operation["operation_id"], plan_digest=operation["plan_digest"],
            idempotency_key=operation["idempotency_key"], actor_ref="user:guest", subnet_ref="subnet:guest", capability="applications.apply")
        assert applied.status == "succeeded", applied
        assert guest.store.get_installation(app.application_id).installed_release_digest == digest
        assert guest_hooks.version == plan.release.version
        assert receiver.plan_install(issued["link"], actor_ref="user:guest", subnet_ref="subnet:guest")["status"] == "already_installed"
        kind = workspace_release_kind(guest.store, app.application_id, digest)
        assert kind == ("prerelease" if stage == "beta" else "stable")
        dashboard = project_application_dashboard({
            "application": guest.store.get_application(app.application_id).to_dict(),
            "installed_release": guest.store.get_release(app.application_id, digest).to_dict(),
            "lifecycle": {"runtime": {"release_digest": digest, "source": "stable_installation",
                                     "admission_kind": "installed_prerelease" if stage == "beta" else "stable"}},
        }, local_subnet_ref="subnet:guest")
        assert dashboard["active_position_id"] == f"private_{stage}"
        if stage == "beta":
            data.parent.mkdir(parents=True, exist_ok=True)
            data.write_text('{"guest": "retained"}', encoding="utf-8")
            if not observed_catalog:
                publisher.store.set_channel(app.application_id, "stable", digest, expected_release_digest=None)
                stable_invitation = issuer.issue(app.application_id, **{**invitation, "stage": "stable",
                    "idempotency_key": "share-same-digest-as-stable"})
                stable_review = receiver.plan_install(stable_invitation["link"], actor_ref="user:guest", subnet_ref="subnet:guest")
                assert stable_review["status"] == "already_installed" and stable_review["stage"] == "stable"
                assert guest.store.get_installation(app.application_id).revision == 1
                receiver.plan_install(issued["link"], actor_ref="user:guest", subnet_ref="subnet:guest")
                assert workspace_release_kind(guest.store, app.application_id, digest) == "stable"
    assert data.read_text(encoding="utf-8") == '{"guest": "retained"}'


def test_local_health_failure_restores_lock_source_runtime_and_data(tmp_path):
    from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock
    executor, hooks, plans, plan = _local_guarded_executor(tmp_path)
    assert executor(plan("install", 0))["status"] == "active"
    old_lock = load_workspace_lock(executor.workspace_root / ".adaos/workspace.lock.json").to_dict()
    data = executor.snapshots.data_root / "app_test/state.json"
    data.parent.mkdir(parents=True);data.write_text('retained', encoding="utf-8")
    hooks.fail_version = "1.1.0"
    result = executor(plan("update", 1))
    assert result["status"] == "failed", result
    assert result["restore_receipt"]["status"] == "restored"
    assert hooks.active == "1.0.0"
    assert load_workspace_lock(executor.workspace_root / ".adaos/workspace.lock.json").to_dict() == old_lock
    assert data.read_text() == 'retained'
    assert "1.0.0" in (executor.workspace_root / "skills/worker/skill.yaml").read_text()


def test_local_unknown_compensation_does_not_repeat_hooks_or_restore_data(tmp_path, monkeypatch):
    executor, hooks, plans, plan = _local_guarded_executor(tmp_path)
    assert executor(plan("install", 0))["status"] == "active"
    hooks.fail_version = "1.1.0"
    hooks.fail_activation = "1.0.0"
    restored = []
    monkeypatch.setattr(executor.snapshots, "restore", lambda ref: restored.append(ref))
    result = executor(plan("update", 1))
    assert result["status"] == "unknown", result
    assert result["compensation_error"]
    assert hooks.calls == ["1.0.0", "1.1.0", "1.0.0"]
    assert restored == []


def test_local_failure_before_mutation_restores_desired_without_running_hooks(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline.activation import WorkspaceActivationManager, ActivationError
    executor, hooks, plans, plan = _local_guarded_executor(tmp_path)
    assert executor(plan("install", 0))["status"] == "active"
    def fail(*args, **kwargs):
        raise ActivationError("reviewed lock no longer admissible")
    monkeypatch.setattr(WorkspaceActivationManager, "activate", fail)
    result = executor(plan("update", 1))
    assert result["status"] == "failed", result
    assert hooks.calls == ["1.0.0"]
    desired = executor.runtime.store.get_deployment("application-deployment:app_test")
    assert desired.release_digest == plans[0].release.release_digest


@pytest.mark.parametrize("drifted", [False, True])
def test_local_noop_observes_healthy_pointer_and_repairs_only_real_runtime_drift(tmp_path, drifted):
    executor, hooks, plans, plan = _local_guarded_executor(tmp_path)
    assert executor(plan("install", 0))["status"] == "active"
    release = ProjectRelease(project_id="app", version="1.2.0", source_ref=SOURCE,
        components=plans[0].packages, validation_evidence=({"status": "passed"},)).seal()
    successor = ReleasePlan(release=release, packages=plans[0].packages, bindings=(), reverse_consumers={})
    executor.runtime.releases.plans[release.release_digest] = successor
    request = _plan("update", successor, source_digest=plans[0].release.release_digest)
    request["components"] = plan("install", 0)["components"]
    if drifted:
        hooks.active = "stale-native-pointer"
    result = executor(request)
    assert result["status"] == "active", result
    assert hooks.active == "1.0.0"
    assert hooks.calls == (["1.0.0", "1.0.0"] if drifted else ["1.0.0"])
    changes = result["deployment_plan"]["changes"]
    assert changes[0]["action"] == "noop"
