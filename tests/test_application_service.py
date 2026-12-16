from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import jsonschema
import pytest

from adaos.domain.application import (
    Application,
    ApplicationInstallation,
    ApplicationOperation,
    ApplicationRelease,
)
from adaos.domain.application_access import (
    ApplicationPermissionProfile,
    normalize_application_roles,
)
from adaos.domain.artifact_release import (
    ArtifactPackageRef,
    ArtifactSourceRef,
    ProjectCompositionLock,
    ProjectDependencyLock,
    ProjectMemberLock,
    ProjectRelease,
    ResolvedDependency,
    canonical_payload_digest,
)
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import (
    ApplicationPlanConflict,
    ApplicationRevisionConflict,
    ApplicationRolloutError,
    ApplicationRolloutService,
    ApplicationService,
    ApplicationServiceError,
    ApplicationStore,
    ApplicationStoreError,
    GitStableSourcePublisher,
    StableSourceProjectionService,
)


DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64
DIGEST_D = "sha256:" + "d" * 64


def _native_admission(application_id: str, release_digest: str) -> dict[str, object]:
    resolution_ref = f"application-resolution:{application_id}/production/exact"
    resolution_digest = DIGEST_C
    return {
        "schema": "adaos.application.cbs_admission.v1",
        "status": "admitted",
        "application_ref": f"application:{application_id}",
        "project_release_digest": release_digest,
        "admission_digest": DIGEST_D,
        "requirements_total": 1,
        "requirements_resolved": 1,
        "resolutions": [
            {
                "resolution_ref": resolution_ref,
                "resolution_digest": resolution_digest,
                "project_release_digest": release_digest,
            }
        ],
        "plans": [
            {
                "application_resolution_ref": resolution_ref,
                "application_resolution_digest": resolution_digest,
                "plan_digest": DIGEST_B,
            }
        ],
    }


def _apply_reviewed(
    service: ApplicationService, operation: ApplicationOperation
) -> ApplicationOperation:
    return service.apply_operation(
        operation.operation_id,
        plan_digest=operation.plan_digest,
        idempotency_key=operation.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )


def _application(
    application_id: str = "app_recipes", project_id: str = "recipes"
) -> Application:
    return Application(
        application_id=application_id,
        legacy_project_id=project_id,
        publisher_ref="subnet:sn_home",
        slug=project_id,
        display={"title": project_id.title(), "summary": None},
        visibility="public",
        entrypoints=(
            {"entrypoint_id": "main", "presentation_ref": "scenario:recipes"},
        ),
        publisher={
            "publisher_ref": "subnet:sn_home",
            "display_name": "Home",
            "subnet_short_ref": "sn_home",
            "release_key_ref": "subnet-key:release-signing:1",
            "release_key_fingerprint": DIGEST_C,
            "home_zone": "local-dev",
            "trust_relation": "local",
        },
    )


def _release(
    *,
    application_id: str = "app_recipes",
    project_id: str = "recipes",
    version: str = "1.0.0",
    package_digest: str = DIGEST_A,
    lifecycle: str = "trial",
    permissions: tuple[str, ...] = ("workspace.read", "workspace.write"),
    with_worker: bool = False,
    with_shared_dependency: bool = False,
    scenario_id: str = "recipes",
) -> ApplicationRelease:
    source = ArtifactSourceRef(
        forge="github",
        repository=f"inimatic/{project_id}",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=(f"projects/{project_id}/",),
    )
    package = ArtifactPackageRef(
        kind="scenario",
        artifact_id=scenario_id,
        version=version,
        digest=package_digest,
        manifest_digest=DIGEST_C,
        source_ref=source,
    )
    components = (package,)
    if with_worker:
        components = (
            package,
            ArtifactPackageRef(
                kind="skill",
                artifact_id="recipes-worker",
                version=version,
                digest=DIGEST_B,
                manifest_digest=DIGEST_C,
                source_ref=source,
            ),
        )
    project_release = ProjectRelease(
        project_id=project_id,
        version=version,
        source_ref=source,
        components=components,
        resolved_dependencies=(
            (
                ResolvedDependency(
                    kind="skill",
                    artifact_id="shared-mail-provider",
                    version="1.0.0",
                    package_digest=DIGEST_C,
                    version_spec="^1",
                ),
            )
            if with_shared_dependency
            else ()
        ),
        permissions=permissions,
        validation_evidence=({"status": "passed"},),
    ).seal()
    return ApplicationRelease(
        application_id=application_id,
        publisher_ref="subnet:sn_home",
        project_release=project_release,
        accepted_candidate_id=f"candidate.{project_id}.{version}",
        acceptance_evidence=(
            {"decision": "accepted", "release_digest": project_release.release_digest},
        ),
        provenance_refs=(DIGEST_C,),
        lifecycle=lifecycle,
    )


@pytest.fixture
def service(tmp_path: Path) -> ApplicationService:
    result = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    result.register(_application())
    return result


def _admission_rejected_update(service):
    source = service.register_release(_release())
    installed = service.plan_operation("app_recipes", "install", release_digest=source.release_digest,
        expected_revision=0, actor_ref="user:owner", subnet_ref="subnet:sn_home",
        capability="applications.plan", idempotency_key="admission-source")
    _apply_reviewed(service, installed)
    target = service.register_release(_release(version="1.1.0", package_digest=DIGEST_B))
    planned = service.plan_operation("app_recipes", "update", release_digest=target.release_digest,
        expected_revision=1, actor_ref="user:owner", subnet_ref="subnet:sn_home",
        capability="applications.plan", idempotency_key="admission-target")
    result = {"ok": False, "status": "failed", "reason": "native_cbs_admission_required",
        "snapshot_receipt": None, "cbs_admission": {
            "schema": "adaos.application.cbs_admission_failure.v1", "status": "failed",
            "error_type": "PortableContractConflict", "message": "Contract identity conflicts with installed content."}}
    return planned, result, service.store.get_installation("app_recipes")


def test_admission_rejection_does_not_require_a_snapshot_or_change_installation(service):
    planned, result, original = _admission_rejected_update(service)
    service.executor = lambda plan: result
    rejected = _apply_reviewed(service, planned)
    assert rejected.status == "failed"
    assert rejected.recovery_reason == "native_cbs_admission_required"
    assert rejected.result == result
    assert service.store.get_installation("app_recipes") == original
    with pytest.raises(ApplicationServiceError, match="operation cannot apply from failed"):
        _apply_reviewed(service, planned)


@pytest.mark.parametrize('summary', [False, True])
def test_pinned_release_does_not_hide_new_public_release(service, summary):
    planned, _, installed = _admission_rejected_update(service)
    service.store.set_channel('app_recipes', 'stable', planned.plan['release_digest'], expected_release_digest=None)
    sub = service.store.get_subscription('app_recipes')
    service.set_subscription('app_recipes', update_track='stable', update_policy='pinned', paused=False,
        pinned_release_digest=installed.installed_release_digest, expected_revision=sub.revision)
    model = service.list_models(summary=summary)[0]
    assert model['update_available']
    assert not model['auto_update_enabled']
    assert model['effective_release']['release_digest'] == installed.installed_release_digest
    assert model['update_offer']['release_digest'] == planned.plan['release_digest']


def test_same_release_plan_explains_runtime_restoration(service):
    _, _, installed = _admission_rejected_update(service)
    plan = service.plan_operation('app_recipes', 'update', release_digest=installed.installed_release_digest,
        expected_revision=installed.revision, actor_ref='user:owner', subnet_ref='subnet:sn_home',
        capability='applications.plan', idempotency_key='restore-runtime')
    assert plan.plan['purpose'] == 'restore_runtime'
    assert plan.plan['can_apply']
    assert 'version will not change' in plan.plan['review_summary']


def test_same_release_restoration_does_not_rebind_other_applications_or_read_unrelated_packages(service, monkeypatch):
    _, _, installed = _admission_rejected_update(service)
    release = service.store.get_release('app_recipes', installed.installed_release_digest)
    monkeypatch.setattr(service, '_release_package_refs', lambda *_: pytest.fail('No provider release changed'))
    review = service.plan_operation('app_recipes', 'update', release_digest=release.release_digest,
        expected_revision=installed.revision, actor_ref='user:owner', subnet_ref='subnet:sn_home',
        capability='applications.plan', idempotency_key='same-release-restore')
    assert review.plan['shared_dependency_rebindings'] == []


def test_historical_snapshot_error_with_retained_admission_rejection_can_reconcile(service):
    planned, result, original = _admission_rejected_update(service)
    applying = service._transition_operation(planned, "applying")
    broken = service._transition_operation(applying, "unknown", result=result,
        recovery_reason="required_snapshot_receipt_invalid")
    reconciled = service.reconcile_operation(broken.operation_id,
        observer=lambda op: pytest.fail("A conclusive retained pre-activation rejection must not replay deployment"))
    assert reconciled.status == "failed"
    assert reconciled.result == result
    assert service.store.get_installation("app_recipes") == original


def test_core_recovery_exposes_retained_rejection_without_external_replay(service, monkeypatch):
    from types import SimpleNamespace
    from adaos.services.applications import operation_recovery

    planned, result, original = _admission_rejected_update(service)
    applying = service._transition_operation(planned, "applying")
    broken = service._transition_operation(applying, "unknown", result=result,
        recovery_reason="required_snapshot_receipt_invalid")
    service.executor = lambda _: pytest.fail("Recovery must not replay the rejected deployment")
    ops = SimpleNamespace(store=service.store, service=service, _authorize=lambda *args: None)
    monkeypatch.setattr(operation_recovery, "ApplicationLifecycleOperations", lambda _: ops)
    recovered = operation_recovery.recover_core_operation(None, broken.operation_id,
        plan_digest=broken.plan_digest, actor_ref=broken.actor_ref, subnet_ref=broken.subnet_ref,
        capability="applications.recover")
    assert recovered["status"] == "failed" and recovered["result"] == result
    assert service.store.get_installation("app_recipes") == original


def test_core_recovery_requires_the_original_actor_and_exact_plan(service, monkeypatch):
    from types import SimpleNamespace
    from adaos.services.applications import operation_recovery

    planned, result, original = _admission_rejected_update(service)
    applying = service._transition_operation(planned, "applying")
    broken = service._transition_operation(applying, "unknown", result=result,
        recovery_reason="required_snapshot_receipt_invalid")
    ops = SimpleNamespace(store=service.store, service=service, _authorize=lambda *args: None)
    monkeypatch.setattr(operation_recovery, "ApplicationLifecycleOperations", lambda _: ops)
    for actor, digest in [("user:other", broken.plan_digest), (broken.actor_ref, "sha256:" + "0" * 64)]:
        with pytest.raises(PermissionError, match="Exact retained operation authority"):
            operation_recovery.recover_core_operation(None, broken.operation_id,
                plan_digest=digest, actor_ref=actor, subnet_ref=broken.subnet_ref,
                capability="applications.recover")
    assert service.store.get_operation(broken.operation_id).status == "unknown"
    assert service.store.get_installation("app_recipes") == original


@pytest.mark.parametrize("changes", [
    {"reason": "provider_failed_after_activation"},
    {"deployment_operation": {"state": "partial"}},
    {"cbs_admission": None},
])
def test_other_failures_without_a_required_snapshot_remain_unknown(service, changes):
    planned, result, original = _admission_rejected_update(service)
    result.update(changes)
    service.executor = lambda plan: result
    uncertain = _apply_reviewed(service, planned)
    assert uncertain.status == "unknown"
    assert uncertain.recovery_reason == "required_snapshot_receipt_invalid"
    assert service.store.get_installation("app_recipes") == original


def test_native_workspace_publication_adoption_requires_exact_closure(service):
    from adaos.domain.artifact_release import WorkspaceLock, WorkspaceSlot

    release = service.register_release(_release())
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-09-15T00:00:00Z",
        slots=(
            WorkspaceSlot(
                slot_id="main",
                project_id="recipes",
                release="recipes@1.0.0",
                release_digest=release.release_digest,
            ),
        ),
        components=release.project_release.components,
    )
    installed = service.reconcile_workspace_installation(
        "app_recipes", release.release_digest, lock
    )
    assert installed.status == "active" and installed.revision == 1
    assert installed.component_refs[0]["lifecycle"] == "bound"
    assert (
        service.reconcile_workspace_installation(
            "app_recipes", release.release_digest, lock
        )
        == installed
    )
    assert not service.store.get_channels("app_recipes")["channels"]
    from dataclasses import replace

    with pytest.raises(ApplicationServiceError, match="closure"):
        service.reconcile_workspace_installation(
            "app_recipes", release.release_digest, replace(lock, components=())
        )
    with pytest.raises(ApplicationServiceError, match="exact"):
        service.reconcile_workspace_installation(
            "app_recipes", release.release_digest, replace(lock, slots=())
        )


def test_store_enforces_one_to_one_legacy_project_mapping(tmp_path: Path) -> None:
    store = ApplicationStore(tmp_path)
    store.save_application(_application(), expected_revision=0)

    with pytest.raises(ApplicationStoreError, match="already mapped"):
        store.save_application(
            _application("app_other", "recipes"), expected_revision=0
        )


def test_store_deletes_only_exact_unpublished_unreferenced_application(
    tmp_path: Path,
) -> None:
    store = ApplicationStore(tmp_path)
    store.save_application(_application(), expected_revision=0)

    with pytest.raises(ApplicationRevisionConflict):
        store.delete_unpublished_application("app_recipes", expected_revision=0)

    result = store.delete_unpublished_application("app_recipes", expected_revision=1)

    assert result["definition_removed"] is True
    with pytest.raises(FileNotFoundError):
        store.get_application("app_recipes")


def test_store_refuses_to_delete_application_with_release(tmp_path: Path) -> None:
    store = ApplicationStore(tmp_path)
    store.save_application(_application(), expected_revision=0)
    store.put_release(_release())

    with pytest.raises(ApplicationStoreError, match="releases"):
        store.delete_unpublished_application("app_recipes", expected_revision=1)


def test_catalog_summary_omits_full_release_closure(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    service.move_channel(
        "app_recipes",
        "stable",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )

    summary = service.list_models(summary=True)[0]
    full = service.list_models()[0]

    assert summary["schema"] == "adaos.application.catalog_summary.v1"
    assert summary["marketplace_release"]["version"] == "1.0.0"
    assert "components" not in summary["marketplace_release"]["project_release"]
    assert set(summary["marketplace_release"]["project_release"]["catalog"]) <= {"icon"}
    assert "release" not in summary["effective_release"]
    assert (
        full["effective_release"]["release"]["release_digest"] == release.release_digest
    )


def test_single_summary_does_not_expand_managed_projects(service, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('A header read must not enumerate managed projects')
    monkeypatch.setattr(service.store,'list_managed_applications',forbidden)
    summary=service.get_model('app_recipes',summary=True)
    assert summary['application']['application_id']=='app_recipes'
    assert 'managed_projects' not in summary


def test_catalog_and_single_summary_do_not_load_execution_plans(service, monkeypatch):
    from dataclasses import replace
    from adaos.services.applications import store as store_module

    release = service.register_release(_release())
    planned = service.plan_operation('app_recipes', 'install', release_digest=release.release_digest,
        expected_revision=0, actor_ref='user:owner', subnet_ref='subnet:sn_home',
        capability='applications.plan', idempotency_key='summary-operation')
    original = planned.to_dict()
    original['release_digest'] = planned.plan.get('release_digest')
    original_copy = store_module.copy.deepcopy
    def bounded_copy(value, *args, **kwargs):
        if isinstance(value, ApplicationOperation):
            raise AssertionError('A summary must not traverse an operation execution payload')
        return original_copy(value, *args, **kwargs)
    monkeypatch.setattr(store_module.copy, 'deepcopy', bounded_copy)
    def forbidden(*_args, **_kwargs):
        raise AssertionError('Catalog summaries must not copy historical execution plans')
    monkeypatch.setattr(service.store, 'list_operations', forbidden)
    for row in [service.get_model('app_recipes', summary=True), service.list_models(summary=True)[0]]:
        assert row['operation']['operation_id'] == planned.operation_id
        assert row['operation']['status'] == planned.status
        assert all(row['operation'][key] == original[key] for key in row['operation'])
        assert 'plan' not in row['operation'] and 'result' not in row['operation']
    # Summaries are defensive, and the same stat-checked cache observes a new revision.
    leaked = service.store.latest_operation_summaries()[0]
    leaked['status'] = 'failed'
    assert service.store.latest_operation_summaries()[0]['status'] == planned.status
    advanced = replace(planned, revision=planned.revision + 1, status='applying')
    service.store.save_operation(advanced, expected_revision=planned.revision)
    assert service.get_model('app_recipes', summary=True)['operation']['status'] == 'applying'


@pytest.mark.parametrize('same_release', [False, True])
def test_catalog_failure_tracks_the_selected_release(service, monkeypatch, same_release):
    from dataclasses import replace
    from adaos.services.applications.conditions import application_condition_projection

    monkeypatch.setattr(service, '_runtime_admission',
        lambda *_, **__: {'admission': 'admitted', 'reason': 'TrialActive'})
    old = service.register_release(_release())
    newer = service.register_release(_release(version='1.1.0', package_digest=DIGEST_B))
    operation = service.plan_operation('app_recipes', 'install', release_digest=old.release_digest,
        expected_revision=0, actor_ref='user:owner', subnet_ref='subnet:sn_home',
        capability='applications.plan', idempotency_key='historical-catalog-failure')
    service.store.save_operation(replace(operation, status='failed', revision=operation.revision + 1,
        updated_at='2026-01-01T00:00:00+00:00'), expected_revision=operation.revision)
    selected = old if same_release else newer
    service.select_runtime(webspace_id='desktop', application_id='app_recipes', source='local_trial',
        release_digest=selected.release_digest, runtime_root_ref='trial:replacement', expected_revision=0,
        actor_ref='user:owner', subnet_ref='subnet:sn_home', capability='applications.apply')

    for row in (service.get_model('app_recipes', summary=True),
                service.list_models(installed_only=True, summary=True)[0]):
        assert row['operation']['release_digest'] == old.release_digest
        assert 'plan' not in row['operation']
        attention = application_condition_projection(row)['attention']
        assert attention['status'] == ('degraded' if same_release else 'current')


def test_installed_summary_reads_only_installed_definition_identities(service, monkeypatch):
    release=service.register_release(_release())
    service.store.save_installation(ApplicationInstallation(
        installation_id='install:app_recipes',
        component_refs=({'component_ref':'scenario:recipes','package_digest':DIGEST_A,'lifecycle':'bound'},),
        data_policy='retain',revision=1,
        application_id='app_recipes', installed_release_digest=release.release_digest,
        status='active', created_at='2026-11-04T00:00:00+00:00',updated_at='2026-11-04T00:00:00+00:00'), expected_revision=0)
    def forbidden(*args, **kwargs):
        raise AssertionError('Installed list must not hydrate the complete catalog')
    monkeypatch.setattr(service.store,'list_applications',forbidden)
    rows=service.list_models(installed_only=True,summary=True)
    assert [row['application']['application_id'] for row in rows]==['app_recipes']


def test_catalog_summary_reuses_bulk_channels_and_subscriptions(
    service: ApplicationService, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = service.register_release(_release())
    service.move_channel(
        "app_recipes",
        "stable",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    service.set_subscription(
        "app_recipes",
        update_track="stable",
        update_policy="auto_compatible",
        paused=False,
        expected_revision=0,
    )

    monkeypatch.setattr(
        service.store,
        "get_channels",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("catalog summary must not reread channels per Application")
        ),
    )
    monkeypatch.setattr(
        service.store,
        "get_subscription",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError(
                "catalog summary must not reread subscriptions per Application"
            )
        ),
    )

    summary = service.list_models(summary=True)[0]
    assert summary["channels"]["stable"] == release.release_digest
    assert summary["effective_release"]["release_digest"] == release.release_digest


def test_operation_plan_projects_structured_permission_review(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())

    install = service.plan_operation(
        "app_recipes",
        "install",
        release_digest=release.release_digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="permission-review-install",
    )

    review = install.plan["permission_review"]
    assert review["profile_digest"] == release.permission_profile.digest
    assert review["approval_required"] is True
    assert review["approval_permissions"] == ["workspace.read", "workspace.write"]
    assert [item["requirement"] for item in review["items"]] == ["required", "required"]


def test_component_placement_changes_are_reviewed_and_revision_guarded(
    tmp_path: Path,
) -> None:
    class PlacementExecutor:
        revision = 7
        placements = [
            {"component_ref": "scenario:recipes", "mode": "singleton"},
            {"component_ref": "skill:recipes-worker", "mode": "singleton"},
        ]

        def deployment_snapshot(self, application_id: str):
            assert application_id == "app_recipes"
            return {
                "deployment_id": "application-deployment:app_recipes",
                "release_digest": self.release_digest,
                "revision": self.revision,
                "placements": list(self.placements),
            }

        def __call__(self, plan):
            assert plan["expected_revision"] == self.revision
            change = plan["placement_change"]
            if plan["kind"] in {"relocate_component", "install_component"}:
                for placement in self.placements:
                    if placement["component_ref"] == change["component_ref"]:
                        placement.update(
                            mode="selected_nodes",
                            selected_node_ids=[change["target_node_id"]],
                        )
            else:
                for placement in self.placements:
                    if placement["component_ref"] == change["component_ref"]:
                        placement.update(mode="disabled", selected_node_ids=[])
            self.revision += 1
            return {
                "ok": True,
                "status": "active",
                "deployment": self.deployment_snapshot("app_recipes"),
            }

    executor = PlacementExecutor()
    application_service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=executor,
    )
    application_service.register(_application())
    release = application_service.register_release(_release(with_worker=True))
    executor.release_digest = release.release_digest
    application_service.store.save_installation(
        ApplicationInstallation(
            installation_id="installation:app_recipes",
            application_id="app_recipes",
            installed_release_digest=release.release_digest,
            component_refs=(
                {
                    "component_ref": "scenario:recipes",
                    "package_digest": DIGEST_A,
                    "lifecycle": "bound",
                },
                {
                    "component_ref": "skill:recipes-worker",
                    "package_digest": DIGEST_B,
                    "lifecycle": "bound",
                },
            ),
            data_policy="retain",
            status="active",
            revision=1,
        ),
        expected_revision=0,
    )

    with pytest.raises(ApplicationRevisionConflict):
        application_service.plan_operation(
            "app_recipes",
            "relocate_component",
            component_ref="scenario:recipes",
            target_node_id="node-office",
            expected_revision=6,
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.plan",
            idempotency_key="stale-relocation",
        )

    relocation = application_service.plan_operation(
        "app_recipes",
        "relocate_component",
        component_ref="scenario:recipes",
        target_node_id="node-office",
        expected_revision=7,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="relocation-7",
    )
    assert relocation.plan["placement_change"]["target_node_id"] == "node-office"
    relocated = application_service.apply_operation(
        relocation.operation_id,
        plan_digest=relocation.plan_digest,
        idempotency_key=relocation.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert relocated.status == "succeeded"

    removal = application_service.plan_operation(
        "app_recipes",
        "remove_component",
        component_ref="skill:recipes-worker",
        expected_revision=8,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="component-removal-8",
    )
    removed = application_service.apply_operation(
        removal.operation_id,
        plan_digest=removal.plan_digest,
        idempotency_key=removal.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert removed.status == "succeeded"
    installation = application_service.store.get_installation("app_recipes")
    assert installation.revision == 2
    assert [item["component_ref"] for item in installation.component_refs] == [
        "scenario:recipes"
    ]

    component_install = application_service.plan_operation(
        "app_recipes",
        "install_component",
        component_ref="skill:recipes-worker",
        target_node_id="node-office",
        expected_revision=9,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="component-install-9",
    )
    installed = application_service.apply_operation(
        component_install.operation_id,
        plan_digest=component_install.plan_digest,
        idempotency_key=component_install.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert installed.status == "succeeded"
    installation = application_service.store.get_installation("app_recipes")
    assert installation.revision == 3
    assert [item["component_ref"] for item in installation.component_refs] == [
        "scenario:recipes",
        "skill:recipes-worker",
    ]


@pytest.mark.parametrize(
    ("kind", "reviewed_address"),
    (("install", "target"), ("update", "target"), ("update", "installed")),
)
@pytest.mark.parametrize("change", ("missing", "profile", "roles"))
def test_install_and_update_recheck_exact_access_declarations_before_effects(
    service, monkeypatch, kind, reviewed_address, change,
):
    def review(release, operation, revision):
        return service.plan_operation(
            "app_recipes", operation, release_digest=release.release_digest, expected_revision=revision,
            actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.plan",
            idempotency_key=f"access-declarations-{operation}",
        )

    if kind == "update":
        base = service.register_release(_release())
        assert _apply_reviewed(service, review(base, "install", 0)).status == "succeeded"
    target = service.register_release(_release(version="1.1.0", package_digest=DIGEST_B))
    operation = review(target, kind, int(kind == "update"))
    grants = service.store.list_application_access_grants("app_recipes")
    installations = service.store.list_installations()
    reviewed = base if reviewed_address == "installed" else target
    path = service.store._release_path(reviewed.application_id, reviewed.release_digest)
    if change == "missing":
        path.unlink()
    else:
        if change == "profile":
            profile = reviewed.permission_profile.to_dict()
            profile["required"][0]["purpose"] = "A different purpose for the same declared permission"
            changed = replace(reviewed, permission_profile=profile)
        else:
            changed = replace(reviewed, application_roles=(
                {"id": "reader", "title": "Reader", "assignable_to": ["owner"], "grants": ["app.view"]},
            ))
        assert changed.release_digest == reviewed.release_digest
        path.write_text(json.dumps(changed.to_dict()), encoding="utf-8")
    monkeypatch.setattr(service, "executor", lambda _plan: pytest.fail("an invalid reviewed release reached the executor"))
    blocked = _apply_reviewed(service, operation)
    reason = "application_release_access_unavailable" if change == "missing" else "application_permission_review_changed"
    assert blocked.status == "failed" and blocked.recovery_reason == reason
    assert blocked.result["effects_started"] is False
    assert service.store.get_operation(operation.operation_id) == blocked
    assert service.store.list_application_access_grants("app_recipes") == grants
    assert service.store.list_installations() == installations


@pytest.mark.parametrize("kind", ("install", "update"))
def test_older_review_accepts_declarations_bound_to_the_project_release(service, monkeypatch, kind):
    if kind == "update":
        original = service.register_release(_release())
        initial = service.plan_operation(
            original.application_id, "install", release_digest=original.release_digest, expected_revision=0,
            actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.plan",
            idempotency_key="legacy-review-initial-install",
        )
        assert _apply_reviewed(service, initial).status == "succeeded"
    target = service.register_release(_release(version="1.1.0", package_digest=DIGEST_B))
    permission_review = service._permission_review

    def legacy_review(release, **options):
        value = permission_review(release, **options)
        value.pop("role_model_digest")
        value.pop("previous", None)
        return value

    monkeypatch.setattr(service, "_permission_review", legacy_review)
    reviewed = service.plan_operation(
        target.application_id, kind, release_digest=target.release_digest, expected_revision=int(kind == "update"),
        actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.plan",
        idempotency_key=f"legacy-{kind}-review-declarations",
    )
    if kind == "update":
        service.executor = lambda _plan: {
            "ok": True,
            "status": "succeeded",
            "snapshot_receipt": {"snapshot_ref": "snapshot:older-review:1",
                                 "source_release_digest": original.release_digest,
                                 "consistency_boundary": "artifact_activation_transaction"},
        }
    assert _apply_reviewed(service, reviewed).status == "succeeded"
    assert service.store.get_installation(target.application_id).installed_release_digest == target.release_digest


def test_update_permission_review_requires_only_added_or_elevated_permissions(
    service: ApplicationService, monkeypatch,
) -> None:
    first = service.register_release(_release())
    install = service.plan_operation(
        "app_recipes",
        "install",
        release_digest=first.release_digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="permission-review-base-install",
    )
    service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key=install.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    unchanged = service.register_release(
        _release(version="1.0.1", package_digest=DIGEST_B)
    )
    expanded = service.register_release(
        _release(
            version="1.1.0",
            package_digest=DIGEST_C,
            permissions=("network.fetch", "workspace.read", "workspace.write"),
        )
    )

    full_reads = []
    get_release = service.store.get_release

    def observe_full_release(application_id, release_digest):
        full_reads.append(release_digest)
        return get_release(application_id, release_digest)

    monkeypatch.setattr(service.store, "get_release", observe_full_release)

    unchanged_plan = service.plan_operation(
        "app_recipes",
        "update",
        release_digest=unchanged.release_digest,
        expected_revision=1,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="permission-review-unchanged",
    )
    expanded_plan = service.plan_operation(
        "app_recipes",
        "update",
        release_digest=expanded.release_digest,
        expected_revision=1,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="permission-review-expanded",
    )

    assert unchanged_plan.plan["permission_review"]["approval_required"] is False
    assert expanded_plan.plan["permission_review"]["approval_permissions"] == [
        "network.fetch"
    ]
    assert unchanged_plan.plan["source_version"] == expanded_plan.plan["source_version"] == first.project_release.version
    assert first.release_digest not in full_reads


def test_update_permission_review_agrees_with_access_management_on_role_changes(service):
    from adaos.services.applications.access import ApplicationAccessService
    from adaos.services.applications.access_management import ApplicationAccessManagementService

    baseline = _release()
    declarations = (
        {"id": "owner", "title": "Owner", "grants": ["recipes.read"],
         "assignable_to": ["owner"], "default_for": {"owner": "owner"}},
        {"id": "editor", "title": "Editor", "grants": ["recipes.read"], "assignable_to": ["member"]},
    )
    roles = normalize_application_roles(declarations, known_permissions=baseline.permission_profile.flat_permissions)
    base = service.register_release(replace(baseline, application_roles=roles))
    actor = {"actor_ref": "user:owner", "subnet_ref": "subnet:sn_home"}
    install = service.plan_operation(base.application_id, "install", release_digest=base.release_digest,
        expected_revision=0, capability="applications.plan", idempotency_key="install-role-base", **actor)
    service.apply_operation(install.operation_id, plan_digest=install.plan_digest,
        idempotency_key=install.idempotency_key, capability="applications.apply", **actor)

    expanded_roles = normalize_application_roles((declarations[0], {
        **declarations[1], "grants": ["recipes.read", "recipes.edit"],
    }), known_permissions=baseline.permission_profile.flat_permissions)
    expanded = service.register_release(replace(_release(version="1.1.0", package_digest=DIGEST_B),
                                                application_roles=expanded_roles))
    owner_roles = tuple(role for role in roles if role.role_id == "owner")
    removed = service.register_release(replace(_release(version="1.2.0", package_digest=DIGEST_C), application_roles=owner_roles))
    assert base.permission_profile.digest == expanded.permission_profile.digest == removed.permission_profile.digest
    access = ApplicationAccessManagementService(service)

    def review(release, identity):
        result = service.plan_operation(base.application_id, "update", release_digest=release.release_digest,
            expected_revision=1, capability="applications.plan", idempotency_key=identity, **actor)
        registry_review = access.update_review(base.application_id, old_release_digest=base.release_digest,
                                               new_release_digest=release.release_digest)
        assert result.plan["permission_review"]["approval_required"] == registry_review["review_required"]
        assert result.plan["permission_review"]["approval_permissions"] == []
        return result

    expanded_review = review(expanded, "expand-role")
    assert expanded_review.plan["permission_review"]["diff"]["role_changes"]["elevated"] == ["editor"]
    before_assignment = review(removed, "remove-unused-role")
    assert before_assignment.plan["permission_review"]["approval_required"] is False

    grant = ApplicationAccessService(service).grant_access(base.application_id, release_digest=base.release_digest,
        subject_ref="user:member", application_roles=("editor",), permission_ceiling=("workspace.read",),
        issuer_ref=actor["actor_ref"], idempotency_key="editor-assignment", constraints={"platform_role": "member"})
    blocked = service.apply_operation(before_assignment.operation_id, plan_digest=before_assignment.plan_digest,
        idempotency_key=before_assignment.idempotency_key, capability="applications.apply", **actor)
    assert blocked.status == "failed" and blocked.recovery_reason == "application_role_review_changed"
    assert blocked.result["effects_started"] is False
    assert service.store.get_installation(base.application_id).installed_release_digest == base.release_digest
    assert service.store.get_application_access_grant(grant.grant_id) == grant

    after_assignment = review(removed, "remove-assigned-role").plan["permission_review"]
    assert after_assignment["diff"]["role_changes"]["remap_required"] == ["editor"]
    assert after_assignment["diff"]["role_changes"]["affected_users"] == {}


def test_local_builder_beta_updates_display_flag_without_joining_public_testing(
    service,
):
    release = service.register_release(_release())
    subscription = service.set_subscription(
        "app_recipes",
        update_track="stable",
        update_policy="auto_compatible",
        paused=False,
        expected_revision=0,
    )
    service.select_runtime(
        webspace_id="desktop",
        application_id="app_recipes",
        source="local_trial",
        release_digest=release.release_digest,
        runtime_root_ref="trial:candidate",
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    beta = service.list_models()[0]
    assert beta["use_prerelease"] and beta["local_beta_active"]
    assert beta["installed"] is True
    assert beta["installation"] is None
    assert beta["installed_release"] is None
    assert beta["local_beta_release"]["release_digest"] == release.release_digest
    assert beta["active_release"] == beta["local_beta_release"]
    assert beta["local_beta_releases"] == [beta["local_beta_release"]]
    assert (
        service.list_models(installed_only=True)[0]["application"]["application_id"]
        == "app_recipes"
    )
    assert not beta["prerelease_following"]
    assert service.store.get_subscription("app_recipes") == subscription
    service.select_runtime(
        webspace_id="desktop",
        application_id="app_recipes",
        source="stable_installation",
        release_digest=release.release_digest,
        runtime_root_ref="workspace",
        expected_revision=1,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert not service.list_models()[0]["use_prerelease"]
    service.set_subscription(
        "app_recipes",
        update_track="prerelease",
        update_policy="auto_compatible",
        paused=False,
        expected_revision=1,
    )
    stable = service.list_models()[0]
    assert (
        stable["use_prerelease"]
        and stable["prerelease_following"]
        and not stable["local_beta_active"]
    )


def test_channels_require_first_stable_then_exact_prerelease_promotion(
    service: ApplicationService,
) -> None:
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B, lifecycle="prerelease")
    )

    with pytest.raises(ApplicationServiceError, match="existing stable"):
        service.move_channel(
            "app_recipes",
            "prerelease",
            second.release_digest,
            publisher_ref="subnet:sn_home",
            expected_release_digest=None,
        )

    service.move_channel(
        "app_recipes",
        "stable",
        first.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    service.move_channel(
        "app_recipes",
        "prerelease",
        second.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )

    with pytest.raises(ApplicationServiceError, match="exact current prerelease"):
        service.move_channel(
            "app_recipes",
            "stable",
            first.release_digest,
            publisher_ref="subnet:sn_home",
            expected_release_digest=first.release_digest,
        )

    channels = service.move_channel(
        "app_recipes",
        "stable",
        second.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=first.release_digest,
    )

    assert channels["channels"] == {"stable": second.release_digest}


def test_subscription_keeps_prerelease_intent_when_promoted_digest_becomes_stable(
    service: ApplicationService,
) -> None:
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B, lifecycle="prerelease")
    )
    service.move_channel(
        "app_recipes",
        "stable",
        first.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    service.move_channel(
        "app_recipes",
        "prerelease",
        second.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    service.set_subscription(
        "app_recipes",
        update_track="prerelease",
        update_policy="notify",
        paused=False,
        expected_revision=0,
    )

    assert service.effective_release("app_recipes")["effective_channel"] == "prerelease"
    service.move_channel(
        "app_recipes",
        "stable",
        second.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=first.release_digest,
    )

    effective = service.effective_release("app_recipes")
    assert effective["effective_channel"] == "stable"
    assert effective["update_track"] == "prerelease"
    assert effective["release_digest"] == second.release_digest


def test_prerelease_rollout_is_sticky_and_falls_back_to_stable(
    service: ApplicationService,
) -> None:
    stable = service.register_release(_release())
    prerelease = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B, lifecycle="prerelease")
    )
    service.move_channel(
        "app_recipes",
        "stable",
        stable.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    service.move_channel(
        "app_recipes",
        "prerelease",
        prerelease.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    service.set_subscription(
        "app_recipes",
        update_track="prerelease",
        update_policy="notify",
        paused=False,
        expected_revision=0,
    )
    rollout = ApplicationRolloutService(service)
    rollout.set_policy(
        "app_recipes",
        release_digest=prerelease.release_digest,
        publisher_ref="subnet:sn_home",
        percentage=50,
        paused=False,
        minimum_health_subnets=3,
        failure_threshold=0.5,
        expected_revision=0,
        idempotency_key="stage-half",
    )
    assignments = {
        subnet: rollout.assignment(
            "app_recipes",
            prerelease.release_digest,
            subscriber_subnet_ref=subnet,
        )
        for subnet in (f"subnet:guest-{index}" for index in range(100))
    }
    selected = next(
        subnet for subnet, value in assignments.items() if value["eligible"]
    )
    excluded = next(
        subnet for subnet, value in assignments.items() if not value["eligible"]
    )

    assert (
        rollout.assignment(
            "app_recipes", prerelease.release_digest, subscriber_subnet_ref=selected
        )
        == assignments[selected]
    )
    assert (
        service.effective_release("app_recipes", subscriber_subnet_ref=selected)[
            "release_digest"
        ]
        == prerelease.release_digest
    )
    fallback = service.effective_release("app_recipes", subscriber_subnet_ref=excluded)
    assert fallback["release_digest"] == stable.release_digest
    assert fallback["reason"] == "stable_rollout_fallback"


def test_rollout_health_counts_distinct_subnets_and_halts(
    service: ApplicationService,
) -> None:
    stable = service.register_release(_release())
    prerelease = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B, lifecycle="prerelease")
    )
    service.move_channel(
        "app_recipes",
        "stable",
        stable.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    service.move_channel(
        "app_recipes",
        "prerelease",
        prerelease.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    rollout = ApplicationRolloutService(service)
    rollout.set_policy(
        "app_recipes",
        release_digest=prerelease.release_digest,
        publisher_ref="subnet:sn_home",
        percentage=100,
        paused=False,
        minimum_health_subnets=2,
        failure_threshold=0.5,
        expected_revision=0,
        idempotency_key="health-policy",
    )
    evidence = "sha256:" + "9" * 64
    for key, timestamp in (
        ("guest-failed-1", "2026-09-05T12:00:00+00:00"),
        ("guest-failed-2", "2026-09-05T12:01:00+00:00"),
    ):
        result = rollout.record_health(
            "app_recipes",
            prerelease.release_digest,
            subscriber_subnet_ref="subnet:guest-a",
            outcome="failed",
            installation_revision=1,
            evidence_digest=evidence,
            observed_at=timestamp,
            idempotency_key=key,
        )
    assert result["summary"]["distinct_subnets"] == 1
    halted = rollout.record_health(
        "app_recipes",
        prerelease.release_digest,
        subscriber_subnet_ref="subnet:guest-b",
        outcome="healthy",
        installation_revision=2,
        evidence_digest=evidence,
        observed_at="2026-09-05T12:02:00+00:00",
        idempotency_key="guest-healthy",
    )
    assert halted["halted"] is True
    assert halted["summary"]["failure_rate"] == 0.5
    policy = rollout.get_policy("app_recipes")
    assert policy is not None and policy["status"] == "halted"
    repeated = rollout.record_health(
        "app_recipes",
        prerelease.release_digest,
        subscriber_subnet_ref="subnet:guest-b",
        outcome="healthy",
        installation_revision=2,
        evidence_digest=evidence,
        observed_at="2026-09-05T12:02:00Z",
        idempotency_key="guest-healthy",
    )
    assert repeated["event"] == halted["event"]
    assert repeated["halted"] is True
    rollout_schema = json.loads(
        (
            Path(__file__).parents[1]
            / "src"
            / "adaos"
            / "abi"
            / "application.prerelease-rollout.v1.schema.json"
        ).read_text(encoding="utf-8")
    )
    jsonschema.Draft202012Validator(rollout_schema).validate(policy)
    assert (
        rollout.set_policy(
            "app_recipes",
            release_digest=prerelease.release_digest,
            publisher_ref="subnet:sn_home",
            percentage=100,
            paused=False,
            minimum_health_subnets=2,
            failure_threshold=0.5,
            expected_revision=0,
            idempotency_key="health-policy",
        )["revision"]
        == 1
    )
    with pytest.raises(ApplicationRolloutError, match="explicit resume"):
        rollout.set_policy(
            "app_recipes",
            release_digest=prerelease.release_digest,
            publisher_ref="subnet:sn_home",
            percentage=25,
            paused=False,
            minimum_health_subnets=3,
            failure_threshold=0.5,
            expected_revision=policy["revision"],
            idempotency_key="resume-denied",
        )
    resumed = rollout.set_policy(
        "app_recipes",
        release_digest=prerelease.release_digest,
        publisher_ref="subnet:sn_home",
        percentage=25,
        paused=False,
        minimum_health_subnets=3,
        failure_threshold=0.5,
        expected_revision=policy["revision"],
        idempotency_key="resume-explicit",
        resume_after_halt=True,
    )
    assert resumed["status"] == "active"


def test_runtime_selection_projection_is_compare_and_swap(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())

    first = service.select_runtime(
        webspace_id="desktop",
        application_id="app_recipes",
        source="local_trial",
        release_digest=release.release_digest,
        runtime_root_ref="trial:candidate.recipes.1.0.0",
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    second = service.select_runtime(
        webspace_id="desktop",
        application_id="app_recipes",
        source="stable_installation",
        release_digest=release.release_digest,
        runtime_root_ref="workspace",
        expected_revision=1,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    assert first.revision == 1
    assert second.revision == 2
    with pytest.raises(ApplicationRevisionConflict):
        service.select_runtime(
            webspace_id="desktop",
            application_id="app_recipes",
            source="stable_installation",
            release_digest=release.release_digest,
            runtime_root_ref="workspace",
            expected_revision=1,
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
        )


def test_runtime_channel_switch_updates_all_existing_webspaces(service, monkeypatch):
    release = service.register_release(_release())
    common = dict(
        application_id="app_recipes",
        release_digest=release.release_digest,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    for webspace in ("desktop", "office"):
        service.select_runtime(
            webspace_id=webspace,
            source="local_trial",
            runtime_root_ref="trial:candidate.recipes.1.0.0",
            expected_revision=0,
            **common,
        )
    service.select_runtime(
        webspace_id="desktop",
        source="stable_installation",
        runtime_root_ref="workspace",
        expected_revision=1,
        **common,
    )
    assert (
        service.store.get_runtime_selection("office", "app_recipes").runtime_root_ref
        == "workspace"
    )
    assert service.store.get_runtime_selection("office", "app_recipes").revision == 2
    monkeypatch.setattr(
        service.store,
        "list_applications",
        lambda: pytest.fail("Runtime reads must not scan the entire catalog"),
    )
    assert len(service.store.list_runtime_selections()) == 2
    with pytest.raises(ApplicationRevisionConflict):
        service.select_runtime(
            webspace_id="office",
            source="local_trial",
            runtime_root_ref="trial:candidate.recipes.1.0.0",
            expected_revision=1,
            **common,
        )


def test_install_update_snapshot_and_remove_are_reviewed_durable_operations(
    tmp_path: Path,
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(_application())
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B)
    )
    executor_results = [
        {"ok": True, "status": "succeeded"},
        {
            "ok": True,
            "status": "succeeded",
            "snapshot_receipt": {
                "snapshot_ref": "snapshot:recipes:1",
                "source_release_digest": first.release_digest,
                "consistency_boundary": "artifact_activation_transaction",
            },
        },
        {"ok": True, "status": "removed"},
    ]
    service.executor = lambda _plan: executor_results.pop(0)

    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-1",
        expected_revision=0,
        release_digest=first.release_digest,
    )
    replay = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-1",
        expected_revision=0,
        release_digest=first.release_digest,
    )
    assert replay.operation_id == install.operation_id
    installed = service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key="install-1",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert installed.status == "succeeded"
    assert install.plan["subscription_default"]["update_track"] == "stable"
    assert install.plan["subscription_default"]["update_policy"] == "auto_compatible"
    assert (
        install.plan["review_summary"] == "Review install for Application app_recipes."
    )
    assert install.plan["permissions"] == ["workspace.read", "workspace.write"]
    assert installed.result["subscription"]["update_track"] == "stable"
    assert installed.result["subscription"]["update_policy"] == "auto_compatible"
    assert (
        service.store.get_subscription("app_recipes").update_policy == "auto_compatible"
    )

    update = service.plan_operation(
        "app_recipes",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-1",
        expected_revision=1,
        release_digest=second.release_digest,
    )
    updated = service.apply_operation(
        update.operation_id,
        plan_digest=update.plan_digest,
        idempotency_key="update-1",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert updated.status == "succeeded"
    assert updated.result["installation"]["snapshot_ref"] == "snapshot:recipes:1"

    service.select_runtime(
        webspace_id="desktop",
        application_id="app_recipes",
        source="stable_installation",
        release_digest=second.release_digest,
        runtime_root_ref="workspace",
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    simulation = service.simulate_removal("app_recipes", data_policy="retain")
    assert simulation["components"][0]["remove_package"] is True
    remove = service.plan_operation(
        "app_recipes",
        "remove",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="remove-1",
        expected_revision=2,
        data_policy="retain",
    )
    removed = service.apply_operation(
        remove.operation_id,
        plan_digest=remove.plan_digest,
        idempotency_key="remove-1",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert removed.status == "succeeded"
    assert removed.result["installation"]["status"] == "removed"
    with pytest.raises(FileNotFoundError):
        service.store.get_runtime_selection("desktop", "app_recipes")
    assert service.store.list_runtime_selections() == ()


def test_stale_concurrent_update_is_rejected_before_runtime_execution(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(_application())
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B)
    )

    def executor(plan):
        calls.append(str(plan["idempotency_key"]))
        if plan["kind"] == "update":
            return {
                "ok": True,
                "status": "succeeded",
                "snapshot_receipt": {
                    "snapshot_ref": "snapshot:recipes:concurrent",
                    "source_release_digest": first.release_digest,
                    "consistency_boundary": "artifact_activation_transaction",
                },
            }
        return {"ok": True, "status": "succeeded"}

    service.executor = executor
    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-concurrent",
        expected_revision=0,
        release_digest=first.release_digest,
    )
    _apply_reviewed(service, install)
    updates = [
        service.plan_operation(
            "app_recipes",
            "update",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.plan",
            idempotency_key=f"concurrent-update-{index}",
            expected_revision=1,
            release_digest=second.release_digest,
        )
        for index in (1, 2)
    ]

    _apply_reviewed(service, updates[0])
    with pytest.raises(ApplicationRevisionConflict):
        _apply_reviewed(service, updates[1])

    assert calls == ["install-concurrent", "concurrent-update-1"]
    assert service.store.get_operation(updates[1].operation_id).status == "planned"


def test_update_accepts_exact_installation_materialized_by_executor(
    tmp_path: Path,
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(_application())
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B)
    )
    service.executor = lambda _plan: {"ok": True, "status": "succeeded"}
    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-before-executor-reconcile",
        expected_revision=0,
        release_digest=first.release_digest,
    )
    service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key=install.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    snapshot_ref = "snapshot:recipes:executor-reconcile"

    def reconcile_during_execution(plan):
        current = service.store.get_installation("app_recipes")
        service.store.save_installation(
            ApplicationInstallation(
                installation_id=current.installation_id,
                application_id=current.application_id,
                installed_release_digest=str(plan["release_digest"]),
                component_refs=tuple(plan["components"]),
                shared_project_bindings=service._release_shared_project_bindings(
                    second
                ),
                data_policy=str(plan["data_policy"]),
                status="active",
                revision=current.revision + 1,
                snapshot_ref=snapshot_ref,
                created_at=current.created_at,
            ),
            expected_revision=current.revision,
        )
        return {
            "ok": True,
            "status": "active",
            "snapshot_receipt": {
                "snapshot_ref": snapshot_ref,
                "source_release_digest": first.release_digest,
                "consistency_boundary": "artifact_activation_transaction",
            },
        }

    service.executor = reconcile_during_execution
    update = service.plan_operation(
        "app_recipes",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="executor-reconciles-installation",
        expected_revision=1,
        release_digest=second.release_digest,
    )

    applied = service.apply_operation(
        update.operation_id,
        plan_digest=update.plan_digest,
        idempotency_key=update.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    assert applied.status == "succeeded"
    assert applied.recovery_reason is None
    assert applied.result["installation"]["revision"] == 2
    assert (
        service.store.get_installation("app_recipes").installed_release_digest
        == second.release_digest
    )


def test_update_keeps_unknown_when_executor_materializes_different_installation(
    tmp_path: Path,
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(_application())
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B)
    )
    service.executor = lambda _plan: {"ok": True, "status": "succeeded"}
    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-before-mismatched-reconcile",
        expected_revision=0,
        release_digest=first.release_digest,
    )
    service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key=install.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    snapshot_ref = "snapshot:recipes:mismatched-reconcile"

    def reconcile_wrong_release(_plan):
        current = service.store.get_installation("app_recipes")
        service.store.save_installation(
            ApplicationInstallation(
                installation_id=current.installation_id,
                application_id=current.application_id,
                installed_release_digest=first.release_digest,
                component_refs=current.component_refs,
                data_policy=current.data_policy,
                status="active",
                revision=current.revision + 1,
                snapshot_ref=snapshot_ref,
                created_at=current.created_at,
            ),
            expected_revision=current.revision,
        )
        return {
            "ok": True,
            "status": "active",
            "snapshot_receipt": {
                "snapshot_ref": snapshot_ref,
                "source_release_digest": first.release_digest,
                "consistency_boundary": "artifact_activation_transaction",
            },
        }

    service.executor = reconcile_wrong_release
    update = service.plan_operation(
        "app_recipes",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="executor-materializes-wrong-release",
        expected_revision=1,
        release_digest=second.release_digest,
    )

    applied = service.apply_operation(
        update.operation_id,
        plan_digest=update.plan_digest,
        idempotency_key=update.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    assert applied.status == "unknown"
    assert applied.recovery_reason == "installation_revision_changed_after_execution"


def test_reviewed_install_materializes_exact_approved_access_for_user(
    tmp_path: Path,
) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application())
    profile = ApplicationPermissionProfile.from_mapping(
        {
            "schema": "adaos.application.permission_profile.v1",
            "required": [
                {
                    "id": "workspace.read",
                    "purpose": "Load the installed Application",
                    "approval_policy": "grant_on_install",
                },
                {
                    "id": "workspace.write",
                    "purpose": "Modify shared workspace data",
                    "approval_policy": "explicit",
                },
            ],
            "optional": [],
        }
    )
    roles = normalize_application_roles(
        (
            {
                "id": "owner",
                "title": "Owner",
                "grants": ["app.view"],
                "assignable_to": ["owner"],
                "default_for": {"owner": "owner"},
                "requires_permissions": ["workspace.read"],
            },
        ),
        known_permissions=profile.flat_permissions,
    )
    base = _release()
    release = service.register_release(
        ApplicationRelease(
            application_id=base.application_id,
            publisher_ref=base.publisher_ref,
            project_release=base.project_release,
            accepted_candidate_id=base.accepted_candidate_id,
            acceptance_evidence=base.acceptance_evidence,
            provenance_refs=base.provenance_refs,
            permission_profile=profile,
            application_roles=roles,
            lifecycle=base.lifecycle,
        )
    )
    operation = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-access",
        expected_revision=0,
        release_digest=release.release_digest,
    )

    applied = service.apply_operation(
        operation.operation_id,
        plan_digest=operation.plan_digest,
        idempotency_key=operation.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    access = applied.result["install_access"]
    assert access["status"] == "ready"
    assert access["created"] is True
    assert access["permissions"] == ["workspace.read", "workspace.write"]
    assert access["application_roles"] == ["owner"]
    grants = service.store.list_application_access_grants(
        "app_recipes", subject_ref="user:owner"
    )
    assert len(grants) == 1
    assert grants[0].permission_ceiling == ("workspace.read", "workspace.write")
    assert grants[0].application_roles == ("owner",)
    assert grants[0].reviewed_permission_profile_digest == profile.digest

    replay = service.ensure_install_access(
        "app_recipes",
        release_digest=release.release_digest,
        subnet_ref="subnet:sn_home",
        issuer_ref="user:owner",
    )
    assert replay["status"] == "ready"
    assert replay["created"] is False
    assert (
        len(
            service.store.list_application_access_grants(
                "app_recipes", subject_ref="user:owner"
            )
        )
        == 1
    )

    system_result = service.ensure_install_access(
        "app_recipes",
        release_digest=release.release_digest,
        subnet_ref="subnet:sn_home",
        issuer_ref="system:semantic-registry-reconciliation",
    )
    assert system_result["status"] == "ready"
    assert system_result["grant"]["subject_ref"] == "user:sn_home"
    assert system_result["grant"]["permission_ceiling"] == ["workspace.read"]


def test_local_automation_install_access_uses_owner_and_respects_revocation(tmp_path):
    from adaos.services.agent_context import use_ctx
    from adaos.services.applications.access import ApplicationAccessService

    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(_application())
    profile = ApplicationPermissionProfile.from_mapping({
        "schema": "adaos.application.permission_profile.v1",
        "required": [{"id": "workspace.read", "purpose": "Display the current data"}],
        "optional": [{"id": "workspace.write", "purpose": "Edit data"},
                     {"id": "workspace.inspect", "purpose": "Inspect data", "approval_policy": "explicit"}],
    })
    def reviewed_release(version):
        candidate = _release(version=version)
        project = replace(candidate.project_release, permissions=profile.flat_permissions, release_digest=None).seal()
        return service.register_release(replace(candidate, project_release=project, permission_profile=profile))

    first = reviewed_release("1.0.0")
    updated = reviewed_release("2.0.0")
    actor = "mcp_access_token:reviewer"
    local = SimpleNamespace(settings=SimpleNamespace(owner_id="desktop-owner", subnet_id="sn_home"),
                            paths=SimpleNamespace(state_dir=lambda: tmp_path))

    with use_ctx(local):
        installed = service.ensure_install_access(first.application_id, release_digest=first.release_digest,
            subnet_ref="subnet:sn_home", issuer_ref=actor, reviewed_permissions=profile.flat_permissions)
        assert installed["permissions"] == ["workspace.read"]
        assert installed["grant"]["subject_ref"] == "user:desktop-owner"
        assert installed["grant"]["issuer_ref"] == actor
        prior = service.ensure_install_access(updated.application_id, release_digest=updated.release_digest,
            subnet_ref="subnet:sn_home", issuer_ref=actor)
        assert prior["grant"] == installed["grant"] and prior["created"] is False

        grant = installed["grant"]
        revoked = ApplicationAccessService(service).revoke_access(grant["grant_id"],
            issuer_ref="user:desktop-owner", expected_revision=grant["revision"])
        again = service.ensure_install_access(updated.application_id, release_digest=updated.release_digest,
            subnet_ref="subnet:sn_home", issuer_ref=actor)
        assert again["status"] == "review_required"
        assert service.store.list_application_access_grants(first.application_id) == (revoked,)


def test_install_plans_exact_shared_dependencies_and_reuses_active_reference(
    service: ApplicationService, monkeypatch,
) -> None:
    publisher_release = service.register_release(_release(with_shared_dependency=True))
    navigation = ApplicationRegistryProjection(service.store.state_dir).navigation
    navigation.rebuild(service.store)
    monkeypatch.setattr(service.store, "list_installations",
                        lambda: pytest.fail("a prepared install plan must address its component owners"))
    publisher_plan = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="shared-provider-publisher-install",
        expected_revision=0,
        release_digest=publisher_release.release_digest,
    )
    publisher_dependency = next(
        item
        for item in publisher_plan.plan["components"]
        if item["component_ref"] == "skill:shared-mail-provider"
    )
    assert publisher_dependency == {
        "component_ref": "skill:shared-mail-provider",
        "package_digest": DIGEST_C,
        "lifecycle": "shared",
        "materialization": "activate",
        "reused_from_application_ids": [],
    }
    service.apply_operation(
        publisher_plan.operation_id,
        plan_digest=publisher_plan.plan_digest,
        idempotency_key="shared-provider-publisher-install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    service.register(_application("app_consumer", "consumer"))
    consumer_release = service.register_release(
        _release(
            application_id="app_consumer",
            project_id="consumer",
            with_shared_dependency=True,
        )
    )
    consumer_plan = service.plan_operation(
        "app_consumer",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="shared-provider-consumer-install",
        expected_revision=0,
        release_digest=consumer_release.release_digest,
    )
    consumer_dependency = next(
        item
        for item in consumer_plan.plan["components"]
        if item["component_ref"] == "skill:shared-mail-provider"
    )
    assert consumer_dependency["lifecycle"] == "shared"
    assert consumer_dependency["materialization"] == "reuse"
    assert consumer_dependency["reused_from_application_ids"] == ["app_recipes"]

    remove_provider = service.plan_operation("app_recipes", "remove", actor_ref="user:owner",
        subnet_ref="subnet:sn_home", capability="applications.plan", idempotency_key="retire-shared-provider",
        expected_revision=1)
    service.executor = lambda _plan: {"ok": True, "status": "removed"}
    assert _apply_reviewed(service, remove_provider).status == "succeeded"
    service.executor = lambda _plan: pytest.fail("a removed provider cannot be reused")
    blocked = _apply_reviewed(service, consumer_plan)
    assert blocked.status == "failed"
    assert blocked.recovery_reason == "component_reuse_review_changed"
    assert blocked.result["effects_started"] is False
    assert [item["component_ref"] for item in blocked.result["components"]] == ["skill:shared-mail-provider"]


def test_provider_update_rebinds_compatible_shared_project_consumers(
    tmp_path: Path, monkeypatch,
) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application("provider_app", "provider"))
    service.register(_application("consumer_app", "consumer"))
    source = ArtifactSourceRef(
        forge="github",
        repository="inimatic/shared-provider",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=("projects/shared-provider/",),
    )

    def provider_release(version: str, dependency_digest: str) -> ApplicationRelease:
        scenario = ArtifactPackageRef(
            kind="scenario",
            artifact_id="provider",
            version=version,
            digest=DIGEST_A,
            manifest_digest=DIGEST_C,
            source_ref=source,
        )
        dependency = ArtifactPackageRef(
            kind="skill",
            artifact_id="shared-mail-provider",
            version=version,
            digest=dependency_digest,
            manifest_digest=DIGEST_C,
            source_ref=source,
        )
        project = ProjectRelease(
            project_id="provider",
            version=version,
            source_ref=source,
            components=(scenario, dependency),
            validation_evidence=({"status": "passed"},),
            composition_lock=ProjectCompositionLock(
                project_definition_digest=DIGEST_C,
                profiles=("default",),
                members=(
                    ProjectMemberLock(
                        ref=scenario.key,
                        package_digest=scenario.digest,
                        role="primary",
                        exposure="application",
                        lifecycle="bound",
                        relations=("presents",),
                    ),
                    ProjectMemberLock(
                        ref=dependency.key,
                        package_digest=dependency.digest,
                        role="implementation",
                        exposure="project_only",
                        lifecycle="bound",
                        relations=("realizes",),
                    ),
                ),
                project_dependencies=(),
                entrypoints=(),
                compatibility={},
                lifecycle={},
            ),
        ).seal()
        return ApplicationRelease(
            application_id="provider_app",
            publisher_ref="subnet:sn_home",
            project_release=project,
            accepted_candidate_id=f"candidate.provider.{version}",
            acceptance_evidence=(
                {"decision": "accepted", "release_digest": project.release_digest},
            ),
            provenance_refs=(DIGEST_C,),
            lifecycle="stable",
        )

    provider_v1 = service.register_release(provider_release("1.0.0", DIGEST_C))
    provider_install = service.plan_operation(
        "provider_app",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-provider-v1",
        expected_revision=0,
        release_digest=provider_v1.release_digest,
    )
    service.apply_operation(
        provider_install.operation_id,
        plan_digest=provider_install.plan_digest,
        idempotency_key=provider_install.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    consumer_scenario = ArtifactPackageRef(
        kind="scenario",
        artifact_id="consumer",
        version="1.0.0",
        digest=DIGEST_A,
        manifest_digest=DIGEST_C,
        source_ref=source,
    )
    consumer_project = ProjectRelease(
        project_id="consumer",
        version="1.0.0",
        source_ref=source,
        components=(consumer_scenario,),
        resolved_dependencies=(
            ResolvedDependency(
                kind="skill",
                artifact_id="shared-mail-provider",
                version="1.0.0",
                package_digest=DIGEST_C,
            ),
        ),
        validation_evidence=({"status": "passed"},),
        composition_lock=ProjectCompositionLock(
            project_definition_digest=DIGEST_C,
            profiles=("default",),
            members=(
                ProjectMemberLock(
                    ref=consumer_scenario.key,
                    package_digest=consumer_scenario.digest,
                    role="primary",
                    exposure="application",
                    lifecycle="bound",
                    relations=("presents",),
                ),
            ),
            project_dependencies=(
                ProjectDependencyLock(
                    project_ref="project:provider",
                    version_spec="^1.0",
                    release_digest=str(provider_v1.project_release.release_digest),
                ),
            ),
            entrypoints=(),
            compatibility={},
            lifecycle={},
        ),
    ).seal()
    consumer_release = service.register_release(
        ApplicationRelease(
            application_id="consumer_app",
            publisher_ref="subnet:sn_home",
            project_release=consumer_project,
            accepted_candidate_id="candidate.consumer.1.0.0",
            acceptance_evidence=(
                {
                    "decision": "accepted",
                    "release_digest": consumer_project.release_digest,
                },
            ),
            provenance_refs=(DIGEST_C,),
            lifecycle="stable",
        )
    )
    consumer_install = service.plan_operation(
        "consumer_app",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-consumer",
        expected_revision=0,
        release_digest=consumer_release.release_digest,
    )
    service.apply_operation(
        consumer_install.operation_id,
        plan_digest=consumer_install.plan_digest,
        idempotency_key=consumer_install.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    provider_v11 = service.register_release(provider_release("1.1.0", DIGEST_B))
    navigation = ApplicationRegistryProjection(service.store.state_dir).navigation
    navigation.rebuild(service.store)
    monkeypatch.setattr(service.store, "list_installations",
                        lambda: pytest.fail("a prepared update plan must address its component owners"))
    update = service.plan_operation(
        "provider_app",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-provider-v11",
        expected_revision=1,
        release_digest=provider_v11.release_digest,
    )

    assert update.plan["conflicts"] == []
    assert update.plan["shared_dependency_rebindings"] == [
        {
            "consumer_application_id": "consumer_app",
            "consumer_installation_id": "installation:consumer_app",
            "expected_consumer_revision": 1,
            "component_ref": "skill:shared-mail-provider",
            "from_package_digest": DIGEST_C,
            "to_package_digest": DIGEST_B,
            "provider_project_ref": "project:provider",
            "from_project_release_digest": provider_v1.project_release.release_digest,
            "to_project_release_digest": provider_v11.project_release.release_digest,
            "admitted_by_version_spec": "^1.0",
        }
    ]
    service.executor = lambda _plan: {
        "ok": True,
        "status": "succeeded",
        "snapshot_receipt": {
            "snapshot_ref": "snapshot:provider:1",
            "source_release_digest": provider_v1.release_digest,
            "consistency_boundary": "artifact_activation_transaction",
        },
    }
    applied = service.apply_operation(
        update.operation_id,
        plan_digest=update.plan_digest,
        idempotency_key=update.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    rebound = service.store.get_installation("consumer_app")
    shared = next(
        item
        for item in rebound.component_refs
        if item["component_ref"] == "skill:shared-mail-provider"
    )
    assert shared["package_digest"] == DIGEST_B
    assert rebound.revision == 2
    assert applied.result["shared_dependency_rebindings"][0]["application_id"] == (
        "consumer_app"
    )
    changes = navigation.catalog_changes(after=0, limit=10)
    assert [(item.application_id, item.kind) for item in changes.changes] == [
        ("consumer_app", "upsert"), ("provider_app", "upsert"),
    ]
    assert navigation.diagnostics()["pending_intents"] == 0

    provider_v12 = service.register_release(provider_release("1.2.0", DIGEST_D))
    second_update = service.plan_operation(
        "provider_app",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-provider-v12",
        expected_revision=2,
        release_digest=provider_v12.release_digest,
    )
    assert second_update.plan["conflicts"] == []
    assert (
        second_update.plan["shared_dependency_rebindings"][0]["from_package_digest"]
        == DIGEST_B
    )
    service.executor = lambda _plan: {
        "ok": True,
        "status": "succeeded",
        "snapshot_receipt": {
            "snapshot_ref": "snapshot:provider:2",
            "source_release_digest": provider_v11.release_digest,
            "consistency_boundary": "artifact_activation_transaction",
        },
    }
    second_applied = service.apply_operation(
        second_update.operation_id,
        plan_digest=second_update.plan_digest,
        idempotency_key=second_update.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert second_applied.status == "succeeded"
    rebound_again = service.store.get_installation("consumer_app")
    assert rebound_again.revision == 3
    assert (
        next(
            item
            for item in rebound_again.component_refs
            if item["component_ref"] == "skill:shared-mail-provider"
        )["package_digest"]
        == DIGEST_D
    )
    assert rebound_again.shared_project_bindings == (
        {
            "provider_project_ref": "project:provider",
            "project_release_digest": provider_v12.project_release.release_digest,
            "version_spec": "^1.0",
        },
    )

    provider_v2 = service.register_release(provider_release("2.0.0", DIGEST_C))
    incompatible = service.plan_operation(
        "provider_app",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-provider-v2",
        expected_revision=3,
        release_digest=provider_v2.release_digest,
    )
    assert incompatible.plan["shared_dependency_rebindings"] == []
    assert incompatible.plan["conflicts"] == [
        {
            "component_ref": "skill:shared-mail-provider",
            "requested_digest": DIGEST_C,
            "active_digest": DIGEST_D,
            "active_application_id": "consumer_app",
            "reason": "side_by_side_component_versions_not_supported",
        }
    ]

    provider_v13 = service.register_release(provider_release("1.3.0", DIGEST_C))
    stale = service.plan_operation("provider_app", "update", actor_ref="user:owner", subnet_ref="subnet:sn_home",
        capability="applications.plan", idempotency_key="update-provider-v13", expected_revision=3,
        release_digest=provider_v13.release_digest)
    assert stale.plan["shared_dependency_rebindings"][0]["expected_consumer_revision"] == 3
    service.store.save_installation(replace(rebound_again, revision=4), expected_revision=3)
    service.executor = lambda _plan: pytest.fail("a changed consumer must not dispatch the provider update")
    result = _apply_reviewed(service, stale)
    assert result.status == "failed"
    assert result.recovery_reason == "shared_dependency_rebinding_review_changed"
    assert result.result["effects_started"] is False
    assert result.result["consumer_application_ids"] == ["consumer_app"]
    assert service.store.get_installation("provider_app").installed_release_digest == provider_v12.release_digest


def test_provider_update_rebinds_compatible_direct_component_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application("provider_app", "provider"))
    service.register(_application("consumer_app", "consumer"))
    source = ArtifactSourceRef(
        forge="github",
        repository="inimatic/direct-shared-provider",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=("projects/direct-shared-provider/",),
    )

    def provider_release(version: str, digest: str) -> ApplicationRelease:
        package = ArtifactPackageRef(
            kind="skill",
            artifact_id="shared-mail-provider",
            version=version,
            digest=digest,
            manifest_digest=DIGEST_C,
            source_ref=source,
        )
        project = ProjectRelease(
            project_id="provider",
            version=version,
            source_ref=source,
            components=(package,),
            validation_evidence=({"status": "passed"},),
        ).seal()
        return ApplicationRelease(
            application_id="provider_app",
            publisher_ref="subnet:sn_home",
            project_release=project,
            accepted_candidate_id=f"candidate.provider.{version}",
            acceptance_evidence=(
                {"decision": "accepted", "release_digest": project.release_digest},
            ),
            provenance_refs=(DIGEST_C,),
            lifecycle="stable",
        )

    provider_v1 = service.register_release(provider_release("1.0.0", DIGEST_C))
    install_provider = service.plan_operation(
        "provider_app",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-direct-provider-v1",
        expected_revision=0,
        release_digest=provider_v1.release_digest,
    )
    service.apply_operation(
        install_provider.operation_id,
        plan_digest=install_provider.plan_digest,
        idempotency_key=install_provider.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    consumer_project = ProjectRelease(
        project_id="consumer",
        version="1.0.0",
        source_ref=source,
        components=(
            ArtifactPackageRef(
                kind="scenario",
                artifact_id="consumer",
                version="1.0.0",
                digest=DIGEST_A,
                manifest_digest=DIGEST_C,
                source_ref=source,
            ),
        ),
        resolved_dependencies=(
            ResolvedDependency(
                kind="skill",
                artifact_id="shared-mail-provider",
                version="1.0.0",
                package_digest=DIGEST_C,
                version_spec="^1.0",
            ),
        ),
        validation_evidence=({"status": "passed"},),
    ).seal()
    consumer_release = service.register_release(
        ApplicationRelease(
            application_id="consumer_app",
            publisher_ref="subnet:sn_home",
            project_release=consumer_project,
            accepted_candidate_id="candidate.consumer.direct.1.0.0",
            acceptance_evidence=(
                {
                    "decision": "accepted",
                    "release_digest": consumer_project.release_digest,
                },
            ),
            provenance_refs=(DIGEST_C,),
            lifecycle="stable",
        )
    )
    install_consumer = service.plan_operation(
        "consumer_app",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-direct-consumer",
        expected_revision=0,
        release_digest=consumer_release.release_digest,
    )
    service.apply_operation(
        install_consumer.operation_id,
        plan_digest=install_consumer.plan_digest,
        idempotency_key=install_consumer.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    provider_v11 = service.register_release(provider_release("1.1.0", DIGEST_B))
    update = service.plan_operation(
        "provider_app",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-direct-provider-v11",
        expected_revision=1,
        release_digest=provider_v11.release_digest,
    )
    assert update.plan["conflicts"] == []
    assert update.plan["shared_dependency_rebindings"] == [
        {
            "consumer_application_id": "consumer_app",
            "consumer_installation_id": "installation:consumer_app",
            "expected_consumer_revision": 1,
            "component_ref": "skill:shared-mail-provider",
            "from_package_digest": DIGEST_C,
            "to_package_digest": DIGEST_B,
            "binding_kind": "direct_component",
            "from_component_version": "1.0.0",
            "to_component_version": "1.1.0",
            "admitted_by_version_spec": "^1.0",
        }
    ]
    service.executor = lambda _plan: {
        "ok": True,
        "status": "succeeded",
        "snapshot_receipt": {
            "snapshot_ref": "snapshot:direct-provider:1",
            "source_release_digest": provider_v1.release_digest,
            "consistency_boundary": "artifact_activation_transaction",
        },
    }
    applied = service.apply_operation(
        update.operation_id,
        plan_digest=update.plan_digest,
        idempotency_key=update.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert applied.status == "succeeded"
    rebound = service.store.get_installation("consumer_app")
    assert rebound.shared_project_bindings == ()
    assert (
        next(
            item
            for item in rebound.component_refs
            if item["component_ref"] == "skill:shared-mail-provider"
        )["package_digest"]
        == DIGEST_B
    )

    class _CBSExecutor:
        def __init__(self) -> None:
            self.ensured: list[str] = []

        def ensure_verified_package(self, package: ArtifactPackageRef) -> None:
            self.ensured.append(package.digest)

        def __call__(self, _plan: object) -> dict[str, object]:
            return {
                "ok": True,
                "status": "succeeded",
                "snapshot_receipt": {
                    "snapshot_ref": "snapshot:direct-provider:cbs",
                    "source_release_digest": provider_v11.release_digest,
                    "consistency_boundary": "artifact_activation_transaction",
                },
            }

    executor = _CBSExecutor()
    service.executor = executor
    monkeypatch.setattr(
        "adaos.services.applications.service.shared_skill_contract_fingerprint",
        lambda package, _store: {
            "contract_members": {"identity": "changed" if package.version == "3.0.0" else "stable"},
            "entrypoints": [["binding-definition:mail", "entrypoint:mail"]],
        },
    )

    # The immutable consumer still pins ^1.0, but native CBS semantics are
    # unchanged. Exact verified contract/delivery equivalence therefore
    # admits the topology rebind without weakening the consumer declaration.
    provider_v2 = service.register_release(provider_release("2.0.0", DIGEST_D))
    cbs_update = service.plan_operation(
        "provider_app",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-direct-provider-v2",
        expected_revision=2,
        release_digest=provider_v2.release_digest,
    )
    assert cbs_update.plan["conflicts"] == []
    assert executor.ensured == [DIGEST_D]
    cbs_rebinding = cbs_update.plan["shared_dependency_rebindings"][0]
    assert cbs_rebinding["binding_kind"] == "native_cbs_contract"
    assert cbs_rebinding["admitted_by"] == (
        "exact_capability_binding_and_entrypoint_equivalence"
    )
    assert cbs_rebinding["from_package_digest"] == DIGEST_B
    assert cbs_rebinding["to_package_digest"] == DIGEST_D
    assert cbs_rebinding["evidence_digest"].startswith("sha256:")

    cbs_applied = service.apply_operation(
        cbs_update.operation_id,
        plan_digest=cbs_update.plan_digest,
        idempotency_key=cbs_update.idempotency_key,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    assert cbs_applied.status == "succeeded"
    rebound_cbs = service.store.get_installation("consumer_app")
    assert rebound_cbs.revision == 3
    assert next(
        item
        for item in rebound_cbs.component_refs
        if item["component_ref"] == "skill:shared-mail-provider"
    )["package_digest"] == DIGEST_D

    # Any contract or logical/physical BindingDelivery drift stays closed.
    digest_e = "sha256:" + "e" * 64
    provider_v3 = service.register_release(provider_release("3.0.0", digest_e))
    incompatible = service.plan_operation(
        "provider_app",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-direct-provider-v3",
        expected_revision=3,
        release_digest=provider_v3.release_digest,
    )
    assert incompatible.plan["shared_dependency_rebindings"] == []
    assert incompatible.plan["conflicts"][0]["active_application_id"] == (
        "consumer_app"
    )


def test_update_rebinds_cbs_equivalent_resolved_dependency_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = ArtifactSourceRef(
        forge="github",
        repository="inimatic/shared-runtime-consumers",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=("projects/",),
    )
    voice_v1 = ArtifactPackageRef(
        kind="skill",
        artifact_id="voice_chat_skill",
        version="0.7.7",
        digest=DIGEST_C,
        manifest_digest=DIGEST_A,
        source_ref=source,
    )
    voice_v2 = ArtifactPackageRef(
        kind="skill",
        artifact_id="voice_chat_skill",
        version="0.7.8",
        digest=DIGEST_D,
        manifest_digest=DIGEST_B,
        source_ref=source,
    )

    class Executor:
        def __init__(self) -> None:
            self.packages: dict[tuple[str, str], tuple[ArtifactPackageRef, ...]] = {}
            self.ensured: list[str] = []

        def release_packages(
            self, project_id: str, release_digest: str
        ) -> tuple[ArtifactPackageRef, ...]:
            return self.packages[(project_id, release_digest)]

        def ensure_verified_package(self, package: ArtifactPackageRef) -> None:
            self.ensured.append(package.digest)

        def __call__(self, _plan: object) -> dict[str, object]:
            return {"ok": True, "status": "succeeded"}

    executor = Executor()
    service = ApplicationService(ApplicationStore(tmp_path), executor=executor)
    service.register(_application("consumer_a", "consumer_a"))
    service.register(_application("consumer_b", "consumer_b"))

    def release(
        application_id: str,
        project_id: str,
        version: str,
        scenario_digest: str,
        voice: ArtifactPackageRef,
    ) -> ApplicationRelease:
        scenario = ArtifactPackageRef(
            kind="scenario",
            artifact_id=project_id,
            version=version,
            digest=scenario_digest,
            manifest_digest=DIGEST_A,
            source_ref=source,
        )
        project = ProjectRelease(
            project_id=project_id,
            version=version,
            source_ref=source,
            components=(scenario,),
            resolved_dependencies=(
                ResolvedDependency(
                    kind="skill",
                    artifact_id=voice.artifact_id,
                    version=voice.version,
                    package_digest=voice.digest,
                    version_spec=f"=={voice.version}",
                ),
            ),
            validation_evidence=({"status": "passed"},),
        ).seal()
        result = ApplicationRelease(
            application_id=application_id,
            publisher_ref="subnet:sn_home",
            project_release=project,
            accepted_candidate_id=f"candidate.{project_id}.{version}",
            acceptance_evidence=(
                {"decision": "accepted", "release_digest": project.release_digest},
            ),
            provenance_refs=(DIGEST_A,),
            lifecycle="stable",
        )
        executor.packages[(project_id, result.release_digest)] = (scenario, voice)
        return service.register_release(result)

    a_v1 = release("consumer_a", "consumer_a", "1.0.0", DIGEST_A, voice_v1)
    b_v1 = release("consumer_b", "consumer_b", "1.0.0", DIGEST_B, voice_v1)
    for application_id, installed_release in (
        ("consumer_a", a_v1),
        ("consumer_b", b_v1),
    ):
        operation = service.plan_operation(
            application_id,
            "install",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.plan",
            idempotency_key=f"install-{application_id}",
            expected_revision=0,
            release_digest=installed_release.release_digest,
        )
        _apply_reviewed(service, operation)

    a_v2 = release("consumer_a", "consumer_a", "1.1.0", DIGEST_A, voice_v2)
    monkeypatch.setattr(
        "adaos.services.applications.service.shared_skill_contract_fingerprint",
        lambda _package, _store: {
            "contract_members": {"identity": "voice-v1"},
            "entrypoints": [["binding-definition:voice", "voice.run"]],
        },
    )

    update = service.plan_operation(
        "consumer_a",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-consumer-a",
        expected_revision=1,
        release_digest=a_v2.release_digest,
    )

    assert update.plan["conflicts"] == []
    assert executor.ensured == [DIGEST_D]
    assert update.plan["shared_dependency_rebindings"] == [
        {
            "consumer_application_id": "consumer_b",
            "consumer_installation_id": "installation:consumer_b",
            "expected_consumer_revision": 1,
            "component_ref": "skill:voice_chat_skill",
            "from_package_digest": DIGEST_C,
            "to_package_digest": DIGEST_D,
            "binding_kind": "native_cbs_contract",
            "from_component_version": "0.7.7",
            "to_component_version": "0.7.8",
            "admitted_by": (
                "exact_capability_binding_and_entrypoint_equivalence"
            ),
            "contract_fingerprint": {
                "contract_members": {"identity": "voice-v1"},
                "entrypoints": [["binding-definition:voice", "voice.run"]],
            },
            "evidence_digest": update.plan["shared_dependency_rebindings"][0][
                "evidence_digest"
            ],
        }
    ]


def test_workspace_adoption_requires_resolved_dependency_closure(
    service: ApplicationService,
) -> None:
    from adaos.domain.artifact_release import WorkspaceLock, WorkspaceSlot

    release = service.register_release(_release(with_shared_dependency=True))
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-09-15T00:00:00Z",
        slots=(
            WorkspaceSlot(
                slot_id="main",
                project_id="recipes",
                release="recipes@1.0.0",
                release_digest=release.release_digest,
            ),
        ),
        components=release.project_release.components,
    )

    with pytest.raises(ApplicationServiceError, match="dependency closure"):
        service.reconcile_workspace_installation(
            "app_recipes", release.release_digest, lock
        )


def test_protected_system_application_rejects_remove_before_plan(
    tmp_path: Path,
) -> None:
    payload = _application().to_dict()
    payload["protection"] = {
        "system_application": True,
        "bootstrap_capable": True,
        "active_installation_removable": False,
        "recovery_surfaces": ["cli", "mcp"],
    }
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(Application.from_mapping(payload))
    release = service.register_release(_release())
    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-protected",
        expected_revision=0,
        release_digest=release.release_digest,
    )
    service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key="install-protected",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    with pytest.raises(ApplicationServiceError, match="cannot remove itself"):
        service.plan_operation(
            "app_recipes",
            "remove",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.plan",
            idempotency_key="remove-protected",
            expected_revision=1,
        )


def test_install_default_does_not_replace_an_explicit_subscription(
    tmp_path: Path,
) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application())
    release = service.register_release(_release())
    service.set_subscription(
        "app_recipes",
        update_track="prerelease",
        update_policy="notify",
        paused=False,
        expected_revision=0,
    )

    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-explicit-subscription",
        expected_revision=0,
        release_digest=release.release_digest,
    )
    result = service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key="install-explicit-subscription",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    assert install.plan["subscription_default"] is None
    assert "subscription" not in result.result
    subscription = service.store.get_subscription("app_recipes")
    assert subscription.update_track == "prerelease"
    assert subscription.update_policy == "notify"


def test_shared_component_conflict_is_reported_before_apply(tmp_path: Path) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application())
    service.register(_application("app_other", "other"))
    first = service.register_release(_release())
    conflicting = service.register_release(
        _release(
            application_id="app_other", project_id="other", package_digest=DIGEST_B
        )
    )
    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-recipes",
        expected_revision=0,
        release_digest=first.release_digest,
    )
    service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key="install-recipes",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    plan = service.plan_operation(
        "app_other",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-other",
        expected_revision=0,
        release_digest=conflicting.release_digest,
    )

    assert plan.plan["conflicts"][0]["component_ref"] == "scenario:recipes"
    with pytest.raises(ApplicationPlanConflict):
        service.apply_operation(
            plan.operation_id,
            plan_digest=plan.plan_digest,
            idempotency_key="install-other",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
        )


def test_install_rechecks_component_conflicts_after_review(service, monkeypatch):
    from adaos.sdk import applications as sdk

    service.register(_application("app_other", "other"))
    first = service.register_release(_release())
    conflicting = service.register_release(
        _release(application_id="app_other", project_id="other", package_digest=DIGEST_B)
    )
    ApplicationRegistryProjection(service.store.state_dir).navigation.rebuild(service.store)
    authority = dict(actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.plan")
    stale = service.plan_operation("app_other", "install", release_digest=conflicting.release_digest,
        expected_revision=0, idempotency_key="reviewed-before-conflict", **authority)
    assert stale.plan["can_apply"]
    current = service.plan_operation("app_recipes", "install", release_digest=first.release_digest,
        expected_revision=0, idempotency_key="competing-owner", **authority)
    assert _apply_reviewed(service, current).status == "succeeded"

    dispatched = []

    def execute(plan):
        dispatched.append(plan["application_id"])
        return {"ok": True, "status": "succeeded"}

    service.executor = execute
    result = _apply_reviewed(service, stale)

    assert result.status == "failed"
    assert result.recovery_reason == "component_conflicts_review_changed"
    assert result.result["effects_started"] is False
    assert result.result["conflicts"] == [{
        "component_ref": "scenario:recipes", "requested_digest": DIGEST_B,
        "active_digest": DIGEST_A, "active_application_id": "app_recipes",
        "reason": "side_by_side_component_versions_not_supported",
    }]
    assert dispatched == []
    with pytest.raises(FileNotFoundError):
        service.store.get_installation("app_other")
    assert service.store.list_application_access_grants("app_other") == ()
    monkeypatch.setattr(sdk, "_service", lambda: service)
    explained = sdk.explain_plan(result.operation_id)
    assert explained["conflicts"] == []
    assert explained["current_blocker"]["code"] == result.recovery_reason
    assert explained["current_blocker"]["conflicts"] == result.result["conflicts"]
    retained = sdk.get_operation(result.operation_id)
    assert retained["task"]["error"] == explained["current_blocker"]["message"]
    assert retained["task"]["status"] == "failed"


@pytest.mark.parametrize("recovery", ["none", "interrupted_preflight", "interrupted_abort"])
def test_remove_refuses_to_delete_a_package_acquired_by_another_application_after_review(service, monkeypatch, recovery):
    from adaos.services.applications import aggregate_removal
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict

    service.register(_application("app_other", "other"))
    provider = service.register_release(_release(with_shared_dependency=True))
    consumer = service.register_release(_release(application_id="app_other", project_id="other", with_shared_dependency=True))
    ApplicationRegistryProjection(service.store.state_dir).navigation.rebuild(service.store)
    authority = dict(actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.plan")
    install = service.plan_operation("app_recipes", "install", release_digest=provider.release_digest,
        expected_revision=0, idempotency_key="install-original-provider", **authority)
    assert _apply_reviewed(service, install).status == "succeeded"
    stale = service.plan_operation("app_recipes", "remove", expected_revision=1,
        idempotency_key="reviewed-last-owner", **authority)
    assert all(item["remove_package"] for item in stale.plan["removal"]["components"])
    if recovery != "none":
        def preflight_interrupted(*_):
            raise RuntimeChannelConflict("interrupted before removing packages")

        with monkeypatch.context() as patch:
            patch.setattr(aggregate_removal, "assert_idle_jobs", preflight_interrupted)
            with pytest.raises(RuntimeChannelConflict, match="interrupted before removing packages"):
                _apply_reviewed(service, stale)
        stale = service.store.get_operation(stale.operation_id)
        assert stale.status == "unknown"
        channel = ApplicationRuntimeChannel(service.store.state_dir, "app_recipes")
        assert channel.pending_transitions()
    attach = service.plan_operation("app_other", "install", release_digest=consumer.release_digest,
        expected_revision=0, idempotency_key="attach-new-consumer", **authority)
    assert _apply_reviewed(service, attach).status == "succeeded"
    consumer_before = service.store.get_installation("app_other")

    dispatched = []

    def execute(plan):
        dispatched.append(plan["removal"])
        return {"ok": True, "status": "removed"}

    service.executor = execute
    if recovery == "interrupted_abort":
        def lose_status(*_args, **_kwargs):
            raise RuntimeError("failed status was interrupted after the verified abort")

        with monkeypatch.context() as patch:
            patch.setattr(service, "_reject_review_change", lose_status)
            with service.component_effect_lease(stale), pytest.raises(RuntimeError, match="after the verified abort"):
                aggregate_removal.apply_reviewed_removal(service, stale, recover=True)
        assert not channel.pending_transitions()
        assert service.store.get_operation(stale.operation_id) == stale
    if recovery != "none":
        with service.component_effect_lease(stale):
            blocked = aggregate_removal.apply_reviewed_removal(service, stale, recover=True)
        assert not channel.pending_transitions()
    else:
        blocked = _apply_reviewed(service, stale)
    assert blocked.status == "failed"
    assert blocked.recovery_reason == "component_removal_review_changed"
    assert blocked.result["effects_started"] is False
    if recovery == "interrupted_abort":
        assert blocked.result["component_count"] == 2
        assert blocked.result["blocker_digest"].startswith("sha256:")
    else:
        assert all(item["retained_by_applications"] == ["app_other"] for item in blocked.result["components"])
    assert dispatched == []
    assert service.store.get_installation("app_recipes").status == "active"
    assert service.store.get_installation("app_other") == consumer_before

    retained = service.plan_operation("app_recipes", "remove", expected_revision=1,
        idempotency_key="review-with-shared-consumers", **authority)
    assert _apply_reviewed(service, retained).status == "succeeded"
    assert all(not item["remove_package"] for item in dispatched[0]["components"])
    assert service.store.get_installation("app_other") == consumer_before


def test_remove_recovers_workspace_retirement_without_redelivering_removal(service, monkeypatch):
    from adaos.services.applications.aggregate_removal import apply_reviewed_removal
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    authority = dict(actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.plan")
    release = service.register_release(_release())
    install = service.plan_operation("app_recipes", "install", release_digest=release.release_digest,
        expected_revision=0, idempotency_key="retirement-install", **authority)
    assert _apply_reviewed(service, install).status == "succeeded"
    planned = service.plan_operation("app_recipes", "remove", expected_revision=1,
        idempotency_key="retirement-remove", **authority)
    dispatched, workspace = [], []

    def remove(plan):
        dispatched.append(plan["idempotency_key"])
        return {"ok": True, "status": "removed"}

    def retire(plan, installed):
        assert plan["legacy_project_id"] == "recipes" and installed.installed_release_digest == release.release_digest
        status = "slot_absent" if workspace else "retired"
        workspace.append(status)
        return {"status": status, "workspace_lock_revision": 2}

    remove.retire_workspace_release = retire
    service.executor = remove
    with monkeypatch.context() as guard:
        def lose_installation_write(*args, **kwargs):
            raise OSError("interrupted after Workspace retirement")

        guard.setattr(service.store, "save_installation", lose_installation_write)
        with pytest.raises(OSError, match="interrupted after Workspace retirement"):
            _apply_reviewed(service, planned)
    interrupted = service.store.get_operation(planned.operation_id)
    assert interrupted.status == "unknown"
    assert interrupted.result["removal_executor_receipt"]["status"] == "removed"
    channel = ApplicationRuntimeChannel(service.store.state_dir, "app_recipes")
    assert channel.pending_transitions()

    with service.component_effect_lease(interrupted):
        recovered = apply_reviewed_removal(service, interrupted, recover=True)
    assert recovered.status == "succeeded"
    assert recovered.result["workspace_retirement"] == {"status": "slot_absent", "workspace_lock_revision": 2}
    assert recovered.result["installation"]["status"] == "removed"
    assert not channel.pending_transitions()
    assert dispatched == [planned.idempotency_key]
    assert workspace == ["retired", "slot_absent"]


def test_overlapping_operations_recheck_after_the_first_effect_and_disjoint_work_can_continue(service):
    service.register(_application("app_other", "other"))
    service.register(replace(_application("app_unrelated", "unrelated"),
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:unrelated"},)))
    releases = [
        service.register_release(_release()),
        service.register_release(_release(application_id="app_other", project_id="other", package_digest=DIGEST_B)),
        service.register_release(_release(application_id="app_unrelated", project_id="unrelated", scenario_id="unrelated")),
    ]
    ApplicationRegistryProjection(service.store.state_dir).navigation.rebuild(service.store)
    plans = [service.plan_operation(edition.application_id, "install", release_digest=edition.release_digest,
        expected_revision=0, idempotency_key=f"parallel-{edition.application_id}", actor_ref="user:owner",
        subnet_ref="subnet:sn_home", capability="applications.plan") for edition in releases]
    assert all(plan.plan["can_apply"] for plan in plans)

    provider_dispatched, release_provider, overlapping_dispatched = Event(), Event(), Event()

    def execute(plan):
        if plan["application_id"] == "app_recipes":
            provider_dispatched.set()
            assert release_provider.wait(timeout=15), "test did not release the provider effect"
        if plan["application_id"] == "app_other":
            overlapping_dispatched.set()
        return {"ok": True, "status": "succeeded"}

    service.executor = execute
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(_apply_reviewed, service, plans[0])
        try:
            assert provider_dispatched.wait(timeout=10)
            overlapping = pool.submit(_apply_reviewed, service, plans[1])
            disjoint = pool.submit(_apply_reviewed, service, plans[2])
            assert disjoint.result(timeout=10).status == "succeeded"
            assert not overlapping_dispatched.is_set()
        finally:
            release_provider.set()
        assert first.result(timeout=10).status == "succeeded"
        assert overlapping.result(timeout=10).recovery_reason == "component_conflicts_review_changed"
    assert not overlapping_dispatched.is_set()


def test_apply_accepts_reviewed_operation_identity_from_existing_clients(
    tmp_path: Path,
) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application())
    release = service.register_release(_release())
    plan = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="browser-generated-review-key",
        expected_revision=0,
        release_digest=release.release_digest,
    )

    applied = service.apply_operation(
        plan.operation_id,
        plan_digest=plan.plan_digest,
        idempotency_key=plan.operation_id,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    assert applied.status == "succeeded"


def test_apply_rejects_unrelated_review_identity(tmp_path: Path) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application())
    release = service.register_release(_release())
    plan = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="browser-generated-review-key",
        expected_revision=0,
        release_digest=release.release_digest,
    )

    with pytest.raises(
        ApplicationServiceError,
        match="reviewed plan or idempotency identity does not match",
    ):
        service.apply_operation(
            plan.operation_id,
            plan_digest=plan.plan_digest,
            idempotency_key="different-review-key",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
        )


def test_unknown_executor_outcome_is_not_replayed_blindly(tmp_path: Path) -> None:
    def _unknown(_plan):
        raise TimeoutError("response lost")

    service = ApplicationService(ApplicationStore(tmp_path), executor=_unknown)
    service.register(_application())
    release = service.register_release(_release())
    plan = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-unknown",
        expected_revision=0,
        release_digest=release.release_digest,
    )

    with pytest.raises(TimeoutError):
        service.apply_operation(
            plan.operation_id,
            plan_digest=plan.plan_digest,
            idempotency_key="install-unknown",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
        )

    unknown = service.store.get_operation(plan.operation_id)
    assert unknown.status == "unknown"
    with pytest.raises(ApplicationServiceError, match="cannot apply"):
        service.apply_operation(
            plan.operation_id,
            plan_digest=plan.plan_digest,
            idempotency_key="install-unknown",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
        )


def test_failed_update_requires_verified_snapshot_restore_receipt(
    tmp_path: Path,
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(_application())
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B)
    )
    service.executor = lambda _plan: {"ok": True, "status": "succeeded"}
    install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-before-failure",
        expected_revision=0,
        release_digest=first.release_digest,
    )
    service.apply_operation(
        install.operation_id,
        plan_digest=install.plan_digest,
        idempotency_key="install-before-failure",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    service.executor = lambda _plan: {
        "ok": False,
        "status": "failed",
        "reason": "migration_failed",
        "snapshot_receipt": {
            "snapshot_ref": "snapshot:recipes:failure",
            "source_release_digest": first.release_digest,
            "consistency_boundary": "artifact_activation_transaction",
        },
        "restore_receipt": {
            "snapshot_ref": "snapshot:recipes:failure",
            "restored_release_digest": first.release_digest,
            "status": "restored",
        },
    }
    update = service.plan_operation(
        "app_recipes",
        "update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="failed-update",
        expected_revision=1,
        release_digest=second.release_digest,
    )

    result = service.apply_operation(
        update.operation_id,
        plan_digest=update.plan_digest,
        idempotency_key="failed-update",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    assert result.status == "failed"
    assert (
        service.store.get_installation("app_recipes").installed_release_digest
        == first.release_digest
    )


def test_repeated_restore_receipt_keeps_first_observation_time(tmp_path: Path) -> None:
    store = ApplicationStore(tmp_path)
    snapshot_ref = "snapshot:recipes:retry"
    first = store.put_snapshot_receipt(
        f"restore:{snapshot_ref}",
        {
            "schema": "adaos.application.data_restore.v1",
            "snapshot_ref": snapshot_ref,
            "application_id": "app_recipes",
            "snapshot_digest": DIGEST_A,
            "restored_release_digest": DIGEST_B,
            "status": "restored",
            "restored_at": "2026-09-27T22:18:17+00:00",
        },
    )

    replay = store.put_snapshot_receipt(
        f"restore:{snapshot_ref}",
        {
            **first,
            "restored_at": "2026-09-27T22:35:12+00:00",
        },
    )

    assert replay == first
    with pytest.raises(
        ApplicationStoreError, match="immutable snapshot receipt conflict"
    ):
        store.put_snapshot_receipt(
            f"restore:{snapshot_ref}",
            {**first, "restored_release_digest": DIGEST_C},
        )


def test_read_models_separate_catalog_and_installed_state(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    service.move_channel(
        "app_recipes",
        "stable",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )

    model = service.list_models()[0]

    assert model["available"] is True
    assert model["installed"] is False
    assert model["effective_release"]["release_digest"] == release.release_digest
    assert model["installed_release"] is None
    assert model["marketplace_release"]["version"] == "1.0.0"
    assert model["prerelease_release"] is None
    assert model["auto_update_enabled"] is False
    assert service.list_models(installed_only=True) == []


def test_managed_project_lifecycle_requires_and_preserves_owner(
    service: ApplicationService,
) -> None:
    child_payload = _application(
        "research_project_tlp", "research_project_tlp"
    ).to_dict()
    child_payload.update(
        {
            "visibility": "private",
            "kind": "project",
            "owner_application_id": "app_recipes",
        }
    )
    child = service.register(Application.from_mapping(child_payload))
    child_release = service.register_release(
        _release(
            application_id=child.application_id,
            project_id=child.legacy_project_id,
        )
    )

    with pytest.raises(ApplicationServiceError, match="requires its owner"):
        service.plan_operation(
            child.application_id,
            "install",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.plan",
            idempotency_key="install-managed-before-owner",
            expected_revision=0,
            release_digest=child_release.release_digest,
        )

    owner_release = service.register_release(_release())
    owner_install = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-owner",
        expected_revision=0,
        release_digest=owner_release.release_digest,
    )
    service.apply_operation(
        owner_install.operation_id,
        plan_digest=owner_install.plan_digest,
        idempotency_key="install-owner",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    child_install = service.plan_operation(
        child.application_id,
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-managed-after-owner",
        expected_revision=0,
        release_digest=child_release.release_digest,
    )
    assert child_install.plan["owner_application_id"] == "app_recipes"
    assert child_install.plan["subscription_default"] is None
    service.apply_operation(
        child_install.operation_id,
        plan_digest=child_install.plan_digest,
        idempotency_key="install-managed-after-owner",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    with pytest.raises(FileNotFoundError):
        service.store.get_subscription(child.application_id)
    with pytest.raises(ApplicationServiceError, match="managed Projects are active"):
        service.plan_operation(
            "app_recipes",
            "remove",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.plan",
            idempotency_key="remove-owner-with-project",
            expected_revision=1,
        )
    with pytest.raises(ApplicationServiceError, match="controlled by its owner"):
        service.plan_operation(
            child.application_id,
            "select_track",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.plan",
            idempotency_key="track-managed-project",
            expected_revision=0,
            update_track="prerelease",
        )

    model = service.get_model("app_recipes")
    assert [
        item["application"]["application_id"] for item in model["managed_projects"]
    ] == ["research_project_tlp"]
    assert (
        service.get_model(child.application_id)["owner_application"]["application_id"]
        == "app_recipes"
    )


def test_store_rejects_unknown_or_mutated_managed_project_owner(
    tmp_path: Path,
) -> None:
    store = ApplicationStore(tmp_path)
    payload = _application("research_project_tlp", "research_project_tlp").to_dict()
    payload.update(
        {
            "kind": "project",
            "owner_application_id": "research_workbench",
        }
    )
    project = Application.from_mapping(payload)

    with pytest.raises(
        ApplicationStoreError, match="owner Application is not registered"
    ):
        store.save_application(project, expected_revision=0)

    store.save_application(
        _application("research_workbench", "research_workbench"), expected_revision=0
    )
    saved = store.save_application(project, expected_revision=0)
    assert store.list_managed_applications("research_workbench") == (saved,)

    nested_payload = _application("nested_project", "nested_project").to_dict()
    nested_payload.update(
        {
            "kind": "project",
            "owner_application_id": saved.application_id,
        }
    )
    with pytest.raises(ApplicationStoreError, match="ordinary Application"):
        store.save_application(
            Application.from_mapping(nested_payload), expected_revision=0
        )

    foreign_payload = _application("foreign_project", "foreign_project").to_dict()
    foreign_payload.update(
        {
            "kind": "project",
            "owner_application_id": "research_workbench",
            "publisher_ref": "subnet:foreign",
            "publisher": {
                **foreign_payload["publisher"],
                "publisher_ref": "subnet:foreign",
            },
        }
    )
    with pytest.raises(ApplicationStoreError, match="same publisher"):
        store.save_application(
            Application.from_mapping(foreign_payload), expected_revision=0
        )

    with pytest.raises(ApplicationStoreError, match="kind and owner relationship"):
        store.save_application(
            Application.from_mapping(
                {
                    **saved.to_dict(),
                    "kind": "application",
                    "owner_application_id": None,
                    "revision": 2,
                }
            ),
            expected_revision=1,
        )
    with pytest.raises(ApplicationStoreError, match="with managed Projects"):
        store.delete_unpublished_application("research_workbench", expected_revision=1)


def test_managed_project_install_rechecks_owner_at_apply(tmp_path: Path) -> None:
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
    )
    service.register(_application("research_workbench", "research_workbench"))
    project_payload = _application(
        "research_project_tlp", "research_project_tlp"
    ).to_dict()
    project_payload.update(
        {
            "kind": "project",
            "owner_application_id": "research_workbench",
            "visibility": "private",
        }
    )
    service.register(Application.from_mapping(project_payload))
    owner_release = service.register_release(
        _release(
            application_id="research_workbench",
            project_id="research_workbench",
        )
    )
    project_release = service.register_release(
        _release(
            application_id="research_project_tlp",
            project_id="research_project_tlp",
        )
    )
    owner_install = service.plan_operation(
        "research_workbench",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-research-owner",
        expected_revision=0,
        release_digest=owner_release.release_digest,
    )
    service.apply_operation(
        owner_install.operation_id,
        plan_digest=owner_install.plan_digest,
        idempotency_key="install-research-owner",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    project_install = service.plan_operation(
        "research_project_tlp",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-research-project",
        expected_revision=0,
        release_digest=project_release.release_digest,
    )
    owner_remove = service.plan_operation(
        "research_workbench",
        "remove",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="remove-research-owner",
        expected_revision=1,
    )
    service.apply_operation(
        owner_remove.operation_id,
        plan_digest=owner_remove.plan_digest,
        idempotency_key="remove-research-owner",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    with pytest.raises(ApplicationServiceError, match="requires its owner"):
        service.apply_operation(
            project_install.operation_id,
            plan_digest=project_install.plan_digest,
            idempotency_key="install-research-project",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
        )


def test_update_track_is_a_reviewed_operation_and_does_not_require_runtime_executor(
    tmp_path: Path,
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(_application())
    operation = service.plan_operation(
        "app_recipes",
        "select_track",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="track-prerelease-1",
        expected_revision=0,
        update_track="prerelease",
        update_policy="notify",
    )

    result = service.apply_operation(
        operation.operation_id,
        plan_digest=operation.plan_digest,
        idempotency_key="track-prerelease-1",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    assert result.status == "succeeded"
    assert result.result["subscription"]["update_track"] == "prerelease"
    assert service.store.get_subscription("app_recipes").revision == 1


def test_operation_authority_and_reconnect_cursor_are_enforced(tmp_path: Path) -> None:
    published: list[dict] = []
    service = ApplicationService(
        ApplicationStore(tmp_path),
        executor=lambda _plan: {"ok": True, "status": "succeeded"},
        operation_publisher=published.append,
    )
    service.register(_application())
    release = service.register_release(_release())
    with pytest.raises(ApplicationServiceError, match="applications.plan"):
        service.plan_operation(
            "app_recipes",
            "install",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
            idempotency_key="bad-authority",
            expected_revision=0,
            release_digest=release.release_digest,
        )
    operation = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-events",
        expected_revision=0,
        release_digest=release.release_digest,
    )
    first_page, cursor = service.store.list_operation_events(limit=1)
    assert [item["status"] for item in first_page] == ["planned"]
    assert cursor
    with pytest.raises(ApplicationServiceError, match="authority"):
        service.apply_operation(
            operation.operation_id,
            plan_digest=operation.plan_digest,
            idempotency_key="install-events",
            actor_ref="user:other",
            subnet_ref="subnet:sn_home",
            capability="applications.apply",
        )

    service.apply_operation(
        operation.operation_id,
        plan_digest=operation.plan_digest,
        idempotency_key="install-events",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )
    resumed, checkpoint = service.store.list_operation_events(cursor=cursor)

    assert [item["status"] for item in resumed] == ["applying", "succeeded"]
    assert checkpoint != cursor
    assert [item["status"] for item in published] == [
        "planned",
        "applying",
        "succeeded",
    ]


def test_public_stable_source_projection_is_exact_and_idempotent(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    service.move_channel(
        "app_recipes",
        "stable",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )
    calls = []

    def publish(**kwargs):
        calls.append(kwargs)
        return {
            "repository": "inimatic/recipes",
            "commit": "0123456789abcdef0123456789abcdef01234567",
            "source_revision": kwargs["release"]["project_release"]["source_ref"][
                "revision"
            ],
        }

    projection = StableSourceProjectionService(service, publisher=publish)
    first = projection.publish(
        "app_recipes",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        release_notes="Initial stable",
    )
    repeated = projection.publish(
        "app_recipes",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        release_notes="Initial stable",
    )

    assert first == repeated
    assert first["source_revision"] == release.project_release.source_ref.revision
    assert projection.inspect("app_recipes", release.release_digest) == first
    assert len(calls) == 1


def test_public_application_projection_requires_exact_semantic_and_catalog_receipts(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    service.move_channel(
        "app_recipes",
        "stable",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        expected_release_digest=None,
    )

    def incomplete(**kwargs):
        return {
            "repository": "inimatic/recipes",
            "commit": "0123456789abcdef0123456789abcdef01234567",
            "source_revision": kwargs["release"]["project_release"]["source_ref"][
                "revision"
            ],
        }

    projection = StableSourceProjectionService(service, publisher=incomplete)
    with pytest.raises(ApplicationServiceError, match="public Application catalog"):
        projection.publish(
            "app_recipes",
            release.release_digest,
            publisher_ref="subnet:sn_home",
            release_notes="Public stable",
            require_application_catalog=True,
        )

    def complete(**kwargs):
        descriptor = {"schema": "adaos.semantic_registry.default_distribution.v1",
            "project_id": release.project_release.project_id,
            "project_release_digest": release.release_digest, "bundle_digest": DIGEST_C}
        descriptor["descriptor_digest"] = canonical_payload_digest(descriptor)
        return {
            **incomplete(**kwargs),
            "default_distribution": descriptor,
            "semantic_publication": {
                "status": "prepared",
                "record_count": 3,
            },
            "application_catalog_publication": {
                "status": "prepared",
                "application_id": "app_recipes",
                "release_digest": release.release_digest,
                "projection_digest": DIGEST_C,
            },
        }

    projection = StableSourceProjectionService(service, publisher=complete)
    receipt = projection.publish(
        "app_recipes",
        release.release_digest,
        publisher_ref="subnet:sn_home",
        release_notes="Public stable",
        require_application_catalog=True,
    )

    assert receipt["semantic_publication"]["status"] == "prepared"
    assert receipt["application_catalog_publication"]["application_id"] == (
        "app_recipes"
    )


def test_git_stable_source_publisher_binds_candidate_release_and_registry() -> None:
    application = _application().to_dict()
    release = _release().to_dict()
    calls = []

    def publish_candidate(candidate_id: str, **kwargs):
        calls.append((candidate_id, kwargs))
        return {
            "candidate_id": candidate_id,
            "release_digest": release["release_digest"],
            "publication": {
                "repository": "registry",
                "branch": "main",
                "commit": "fedcba9876543210fedcba9876543210fedcba98",
            },
        }

    publisher = GitStableSourcePublisher(
        publish_candidate,
        repository="https://github.com/inimatic/adaos-registry.git",
        remote="registry",
        branch="main",
    )

    result = publisher(
        application=application,
        release=release,
        release_notes="Stable release notes",
    )

    assert calls == [
        (
            release["accepted_candidate_id"],
            {"remote": "registry", "branch": "main", "message": "Stable release notes"},
        )
    ]
    assert result == {
        "repository": "https://github.com/inimatic/adaos-registry.git",
        "commit": "fedcba9876543210fedcba9876543210fedcba98",
        "source_revision": release["project_release"]["source_ref"]["revision"],
    }


def test_native_cbs_install_commits_exact_stable_runtime_selection(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    service.executor = lambda plan: {
        "ok": True,
        "status": "succeeded",
        "cbs_admission": _native_admission(
            str(plan["application_id"]), str(plan["release_digest"])
        ),
    }
    planned = service.plan_operation(
        "app_recipes",
        "install",
        release_digest=release.release_digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="native-install",
        webspace_id="desktop",
    )

    applied = _apply_reviewed(service, planned)

    assert applied.status == "succeeded"
    assert applied.result["native_cbs_activation"]["status"] == "activated"
    selection = service.store.get_runtime_selection("desktop", "app_recipes")
    assert selection.source == "stable_installation"
    assert selection.release_digest == release.release_digest
    assert selection.revision == 1


def test_legacy_scenario_admission_keeps_compatibility_runtime(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    admission = _native_admission("app_recipes", release.release_digest)
    admission["application_ref"] = "scenario:recipes"
    service.executor = lambda _plan: {
        "ok": True,
        "status": "succeeded",
        "cbs_admission": admission,
    }
    planned = service.plan_operation(
        "app_recipes",
        "install",
        release_digest=release.release_digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="compatibility-install",
    )

    applied = _apply_reviewed(service, planned)

    assert applied.status == "succeeded"
    assert applied.result["native_cbs_activation"] == {
        "status": "compatibility_runtime",
        "changed": False,
        "reason": "compatibility_admission",
    }
    with pytest.raises(FileNotFoundError):
        service.store.get_runtime_selection("desktop", "app_recipes")


@pytest.mark.parametrize("placement_state", ["desktop", "other_room", "unplaced"])
def test_native_cbs_update_advances_reviewed_stable_runtime(
    service: ApplicationService, placement_state: str,
) -> None:
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    first = service.register_release(_release())
    second = service.register_release(
        _release(version="1.1.0", package_digest=DIGEST_B)
    )

    def execute(plan):
        result = {
            "ok": True,
            "status": "succeeded",
            "cbs_admission": _native_admission(
                str(plan["application_id"]), str(plan["release_digest"])
            ),
        }
        if plan["kind"] == "update":
            result["snapshot_receipt"] = {
                "snapshot_ref": "snapshot:native-update",
                "source_release_digest": first.release_digest,
                "consistency_boundary": "artifact_activation_transaction",
            }
        return result

    service.executor = execute
    install = service.plan_operation(
        "app_recipes",
        "install",
        release_digest=first.release_digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="native-install-before-update",
    )
    assert _apply_reviewed(service, install).status == "succeeded"
    channel = ApplicationRuntimeChannel(service.store.state_dir, "app_recipes")
    current = channel.read_snapshot()
    if placement_state == "other_room":
        channel.select(current.selected_edition.place("office"), expected_revision=0, join_existing=True,
                       expected_edition_revision=current.edition_revision)
        current = channel.read_snapshot()
        assert channel.detach_redundant_placement(current.placement("desktop"),
            expected_channel=current.review_payload()) == "detached"
    elif placement_state == "unplaced":
        assert channel.detach_placement(current.placements[0], expected_channel=current.review_payload()) == "detached"
    reviewed = channel.read_snapshot()
    update = service.plan_operation(
        "app_recipes",
        "update",
        release_digest=second.release_digest,
        expected_revision=1,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="native-update",
    )
    assert update.plan["expected_channel"] == reviewed.review_payload()
    assert update.plan["runtime_target"]["kind"] == "edition"
    assert update.plan["runtime_target"]["webspace_id"] is None

    applied = _apply_reviewed(service, update)

    assert applied.status == "succeeded"
    after = channel.read_snapshot()
    assert after.selected_edition.release_digest == second.release_digest
    assert after.edition_revision == reviewed.edition_revision + 1
    assert {s.webspace_id for s in after.placements} == {s.webspace_id for s in reviewed.placements}
    assert after.placements_revision == reviewed.placements_revision + bool(reviewed.placements)
    assert all(s.release_digest == second.release_digest and
               s.revision == reviewed.placement(s.webspace_id).revision + 1 for s in after.placements)
    assert applied.result["native_cbs_activation"]["selected_edition"] == after.selected_edition.to_dict()


def test_unplaced_beta_blocks_workspace_upgrade_but_retains_reviewed_baseline_restore(service):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    first = service.register_release(_release())
    beta = service.register_release(_release(version="1.1.0", package_digest=DIGEST_B))
    service.store.save_installation(ApplicationInstallation(
        installation_id="installation:app_recipes", application_id="app_recipes",
        installed_release_digest=first.release_digest, component_refs=({"component_ref": "scenario:recipes",
            "package_digest": DIGEST_A, "lifecycle": "bound"},), status="active", data_policy="retain",
        revision=1), expected_revision=0)
    common = dict(actor_ref="user:owner", subnet_ref="subnet:sn_home")
    service.select_runtime(webspace_id="desktop", application_id="app_recipes", source="local_trial",
        release_digest=beta.release_digest, runtime_root_ref="trial:candidate", expected_revision=0,
        capability="applications.apply", **common)
    channel = ApplicationRuntimeChannel(service.store.state_dir, "app_recipes")
    selected = channel.read_snapshot()
    assert channel.detach_placement(selected.placements[0], expected_channel=selected.review_payload()) == "detached"
    cut = channel.read_snapshot()
    with pytest.raises(ApplicationServiceError, match="reviewed lifecycle"):
        service.plan_operation("app_recipes", "update", release_digest=beta.release_digest, expected_revision=1,
            capability="applications.plan", idempotency_key="no-implicit-beta-replacement", **common)
    restore = service.plan_operation("app_recipes", "update", release_digest=first.release_digest, expected_revision=1,
        capability="applications.plan", idempotency_key="restore-baseline-retain-beta", **common)
    assert restore.plan["runtime_target"]["kind"] == "preserve_edition"
    assert restore.plan["expected_channel"] == cut.review_payload()
    service.executor = lambda _: {"ok": True, "status": "succeeded",
        "cbs_admission": _native_admission("app_recipes", first.release_digest),
        "snapshot_receipt": {"snapshot_ref": "snapshot:restore-baseline",
            "source_release_digest": first.release_digest, "consistency_boundary": "artifact_activation_transaction"}}
    applied = _apply_reviewed(service, restore)
    assert applied.status == "succeeded"
    assert applied.result["native_cbs_activation"]["status"] == "selected_edition_preserved"
    assert channel.read_snapshot() == cut


def test_aggregate_removal_checks_unplaced_trial_jobs_before_retiring_edition(service, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications import aggregate_removal
    stable = service.register_release(_release())
    beta = service.register_release(_release(version="1.1.0", package_digest=DIGEST_B))
    app_id = "app_recipes"
    service.store.save_installation(ApplicationInstallation(installation_id=f"installation:{app_id}",
        application_id=app_id, installed_release_digest=stable.release_digest,
        component_refs=({"component_ref": "scenario:recipes", "package_digest": DIGEST_A, "lifecycle": "bound"},),
        status="active", data_policy="retain", revision=1), expected_revision=0)
    common = dict(actor_ref="user:owner", subnet_ref="subnet:sn_home")
    service.select_runtime(webspace_id="desktop", application_id=app_id, source="local_trial",
        release_digest=beta.release_digest, runtime_root_ref="trial:candidate", expected_revision=0,
        capability="applications.apply", **common)
    channel = ApplicationRuntimeChannel(service.store.state_dir, app_id)
    selected = channel.read_snapshot()
    assert channel.detach_placement(selected.placements[0], expected_channel=selected.review_payload()) == "detached"
    cut = channel.read_snapshot()
    reviewed = service.plan_operation(app_id, "remove", expected_revision=1, data_policy="retain",
        capability="applications.plan", idempotency_key="unplaced-aggregate-removal", **common)
    assert reviewed.plan["expected_runtime_selections"] == []
    assert reviewed.plan["expected_channel"] == cut.review_payload()
    observed = []
    monkeypatch.setattr(aggregate_removal, "assert_idle_jobs", lambda state, app, root: observed.append(root) or {})
    def execute(_plan):
        assert len(observed) == 2
        assert observed[1].name == "candidate"
        assert channel.pending_transitions()
        return {"ok": True, "status": "removed"}
    service.executor = execute
    removed = _apply_reviewed(service, reviewed)
    assert removed.status == "succeeded"
    after = channel.read_snapshot()
    assert after.selected_edition is None and after.placements == ()
    assert after.edition_revision == cut.edition_revision + 1
    assert service.store.get_installation(app_id).status == "removed"


def test_auto_reconciliation_uses_unplaced_installed_edition_without_placement_scan(service, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.auto_update import ApplicationAutoUpdateService
    old = service.register_release(_release())
    target = service.register_release(_release(version="1.1.0", package_digest=DIGEST_B))
    app_id = "app_recipes"
    service.store.save_installation(ApplicationInstallation(installation_id=f"installation:{app_id}",
        application_id=app_id, installed_release_digest=target.release_digest,
        component_refs=({"component_ref": "scenario:recipes", "package_digest": DIGEST_B, "lifecycle": "bound"},),
        status="active", data_policy="retain", revision=1), expected_revision=0)
    service.select_runtime(webspace_id="desktop", application_id=app_id, source="stable_installation",
        release_digest=old.release_digest, runtime_root_ref="workspace", expected_revision=0,
        actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.apply")
    channel = ApplicationRuntimeChannel(service.store.state_dir, app_id)
    selected = channel.read_snapshot()
    assert channel.detach_placement(selected.placements[0], expected_channel=selected.review_payload()) == "detached"
    cut = channel.read_snapshot()
    monkeypatch.setattr(service.store, "list_runtime_selections",
        lambda: pytest.fail("Logical reconciliation must not scan placements"))
    result = ApplicationAutoUpdateService(service.store.state_dir, service)._reconcile_stable_runtime(
        application_id=app_id, project_id="recipes", release_digest=target.release_digest,
        webspace_id="desktop", actor_ref="service:application-auto-update", subnet_ref="subnet:sn_home")
    assert result["status"] == "reconciled" and result["selection_count"] == 0
    after = channel.read_snapshot()
    assert after.selected_edition.release_digest == target.release_digest and after.placements == ()
    assert after.edition_revision == cut.edition_revision + 1


def test_release_notes_read_existing_publication_journal_without_drafts(service):
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    release = service.register_release(_release())
    coordinator = ApplicationDevelopmentCoordinator(service.store.state_dir)
    common = dict(actor_ref='user:owner', subnet_ref='subnet:sn_home',
        capability='applications.publish', expected_revision=1)
    coordinator.execute('publish_to_registry', 'app_recipes', **common,
        idempotency_key='notes-success',
        intent={'release_digest': release.release_digest, 'release_notes': 'Exact published changes'},
        callback=lambda: {'ok': True})
    coordinator.execute('publish_to_registry', 'app_recipes', **common,
        idempotency_key='notes-failed',
        intent={'release_digest': release.release_digest, 'release_notes': 'Unpublished draft'},
        callback=lambda: {'ok': False})
    observed = service.list_releases('app_recipes')[0]
    assert observed['release_digest'] == release.release_digest
    assert observed['release_notes'] == 'Exact published changes'
    assert observed['notes_status'] == 'available'


def test_install_review_matches_typed_reconnect_contract(service):
    from adaos.services.root_mcp.applications_plane import contracts
    release = service.register_release(_release())
    operation = service.plan_operation('app_recipes', 'install', actor_ref='user:owner',
        subnet_ref='subnet:sn_home', capability='applications.plan', idempotency_key='typed-install-review',
        expected_revision=0, release_digest=release.release_digest)
    for tool in ('applications.plan', 'applications.apply', 'applications.get_operation'):
        contract = next(c for c in contracts() if c.id == tool)
        jsonschema.validate({'operation': operation.to_dict()}, contract.output_schema['properties']['result'])
    assert operation.plan['target_version'] == release.project_release.version
    assert operation.plan['permission_review']['items']
    assert operation.plan['required_apply_capability'] == 'applications.apply'


@pytest.mark.parametrize("receipt_kind", ["exact", "wrong_release", "missing_package", "incomplete", "changed_runtime"])
def test_legacy_local_workspace_update_advances_only_exact_reviewed_runtime(service, receipt_kind):
    from dataclasses import replace
    from adaos.domain.artifact_release import WorkspaceLock, WorkspaceSlot

    first = service.register_release(_release())
    second = service.register_release(_release(version="1.1.0", package_digest=DIGEST_B))
    service.store.save_installation(ApplicationInstallation(
        installation_id="installation:app_recipes", application_id="app_recipes",
        installed_release_digest=first.release_digest, component_refs=({"component_ref": "scenario:recipes",
            "package_digest": DIGEST_A, "lifecycle": "bound"},), status="active",
        data_policy="retain", revision=1), expected_revision=0)
    service.select_runtime(webspace_id="desktop", application_id="app_recipes",
        source="stable_installation", release_digest=first.release_digest, runtime_root_ref="workspace",
        expected_revision=0, actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.apply")
    lock = WorkspaceLock(lock_revision=1, updated_at="2026-10-26T00:00:00Z",
        slots=(WorkspaceSlot(slot_id="recipes", project_id="recipes", release="recipes@1.1.0",
                             release_digest=second.release_digest),), components=second.project_release.components)
    if receipt_kind == "missing_package": lock = replace(lock, components=())
    receipt = {"status": "completed", "release_digest": second.release_digest, "workspace_lock": lock.to_dict()}
    if receipt_kind == "incomplete": receipt["status"] = "preparing"
    if receipt_kind == "wrong_release": receipt["release_digest"] = first.release_digest
    calls = []
    service.executor = lambda _plan: calls.append(_plan["kind"]) or {"ok": True, "status": "succeeded", "workspace_activation": receipt,
        "snapshot_receipt": {"snapshot_ref": "snapshot:legacy-update", "source_release_digest": first.release_digest,
                             "consistency_boundary": "artifact_activation_transaction"}}
    planned = service.plan_operation("app_recipes", "update", release_digest=second.release_digest,
        expected_revision=1, actor_ref="user:owner", subnet_ref="subnet:sn_home",
        capability="applications.plan", idempotency_key="legacy-workspace-update")
    if receipt_kind == "changed_runtime":
        service.select_runtime(webspace_id="desktop", application_id="app_recipes", source="local_trial",
            release_digest=first.release_digest, runtime_root_ref="trial:new-selection", expected_revision=1,
            actor_ref="user:owner", subnet_ref="subnet:sn_home", capability="applications.apply")
    applied = _apply_reviewed(service, planned)
    assert applied.status == ("succeeded" if receipt_kind == "exact" else
                              "failed" if receipt_kind == "changed_runtime" else "unknown")
    if receipt_kind == "changed_runtime":
        assert not calls
        assert applied.result["effects_started"] is False
    selected = service.store.get_runtime_selection("desktop", "app_recipes")
    assert selected.release_digest == (second.release_digest if receipt_kind == "exact" else first.release_digest)


def test_native_cbs_activation_fails_closed_when_runtime_changed_after_review(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    service.executor = lambda plan: {
        "ok": True,
        "status": "succeeded",
        "cbs_admission": _native_admission(
            str(plan["application_id"]), str(plan["release_digest"])
        ),
    }
    planned = service.plan_operation(
        "app_recipes",
        "install",
        release_digest=release.release_digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="native-runtime-conflict",
    )
    service.select_runtime(
        webspace_id="desktop",
        application_id="app_recipes",
        source="local_trial",
        release_digest=release.release_digest,
        runtime_root_ref="trial:changed-after-review",
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    applied = _apply_reviewed(service, planned)

    assert applied.status == "failed"
    assert applied.recovery_reason == "runtime_channel_review_changed"
    assert applied.result["effects_started"] is False
    assert (
        service.store.get_runtime_selection("desktop", "app_recipes").source
        == "local_trial"
    )


def test_native_cbs_reconciliation_can_commit_the_exact_promoted_trial(
    service: ApplicationService,
) -> None:
    release = service.register_release(_release())
    service.store.save_installation(
        ApplicationInstallation(
            installation_id="installation:app_recipes",
            application_id="app_recipes",
            installed_release_digest=release.release_digest,
            component_refs=(
                {
                    "component_ref": "scenario:recipes",
                    "package_digest": DIGEST_A,
                    "lifecycle": "bound",
                },
            ),
            data_policy="retain",
            status="active",
            revision=1,
        ),
        expected_revision=0,
    )
    service.select_runtime(
        webspace_id="desktop",
        application_id="app_recipes",
        source="local_trial",
        release_digest=release.release_digest,
        runtime_root_ref="trial:accepted-candidate",
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    )

    result = service.reconcile_native_runtime_selection(
        application_id="app_recipes",
        release_digest=release.release_digest,
        admission=_native_admission("app_recipes", release.release_digest),
        webspace_id="desktop",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        allow_exact_trial_transition=True,
    )

    assert result["status"] == "activated"
    selection = service.store.get_runtime_selection("desktop", "app_recipes")
    assert selection.source == "stable_installation"
    assert selection.release_digest == release.release_digest
    assert selection.revision == 2
