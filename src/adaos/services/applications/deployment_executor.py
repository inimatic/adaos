from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from adaos.domain.application import ApplicationInstallation, utc_now
from adaos.domain.artifact_release import ArtifactPackageRef, canonical_payload_digest
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.domain.project_deployment import (
    ComponentPlacementPolicy,
    DataRetentionPolicy,
    DeploymentCompatibilityPolicy,
    ProjectDeployment,
    RolloutPolicy,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.project_deployment import (
    DeploymentPrincipal,
    ProjectDeploymentRuntime,
)


class ApplicationDeploymentExecutorError(RuntimeError):
    pass


class ApplicationDataSnapshotStore:
    """Bounded snapshots of the canonical per-Application data namespace."""

    def __init__(
        self,
        state_dir: Path,
        *,
        max_bytes: int = 512 * 1024 * 1024,
        max_files: int = 10_000,
    ) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.max_bytes = int(max_bytes)
        self.max_files = int(max_files)

    @property
    def data_root(self) -> Path:
        path = self.state_dir / "applications" / "data"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def snapshots_root(self) -> Path:
        path = self.state_dir / "applications" / "data_snapshots"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def lock_path(self) -> Path:
        return self.snapshots_root / ".mutation.lock"

    @staticmethod
    def _token(application_id: str) -> str:
        token = str(application_id or "").strip().lower()
        if (
            not token
            or token[0] not in "abcdefghijklmnopqrstuvwxyz0123456789"
            or any(
                char not in "abcdefghijklmnopqrstuvwxyz0123456789_.-" for char in token
            )
        ):
            raise ApplicationDeploymentExecutorError(
                "application_id is invalid for data snapshot"
            )
        return token

    def _inventory(self, root: Path) -> tuple[list[dict[str, Any]], int]:
        records: list[dict[str, Any]] = []
        total = 0
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise ApplicationDeploymentExecutorError(
                        "Application data snapshots reject symbolic links"
                    )
                if not path.is_file():
                    continue
                relative = path.relative_to(root).as_posix()
                size = path.stat().st_size
                total += size
                if len(records) >= self.max_files or total > self.max_bytes:
                    raise ApplicationDeploymentExecutorError(
                        "Application data exceeds snapshot bounds"
                    )
                hasher = hashlib.sha256()
                with path.open("rb") as stream:
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        hasher.update(chunk)
                digest = hasher.hexdigest()
                records.append(
                    {"path": relative, "size_bytes": size, "digest": f"sha256:{digest}"}
                )
        return records, total

    def create(
        self,
        application_id: str,
        *,
        source_release_digest: str,
        consistency_boundary: str,
    ) -> dict[str, Any]:
        token = self._token(application_id)
        source = (self.data_root / token).resolve()
        if source.parent != self.data_root:
            raise ApplicationDeploymentExecutorError(
                "Application data path escaped authority root"
            )
        records, total = self._inventory(source)
        identity = canonical_payload_digest(
            {
                "application_id": token,
                "source_release_digest": source_release_digest,
                "consistency_boundary": consistency_boundary,
                "files": records,
            }
        )
        snapshot_ref = f"application-snapshot:{token}:{identity.split(':', 1)[1]}"
        target = self.snapshots_root / identity.split(":", 1)[1]
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if not target.is_dir():
                temporary = (
                    self.snapshots_root / f".{target.name}.tmp-{uuid.uuid4().hex}"
                )
                temporary.mkdir(parents=True, exist_ok=False)
                try:
                    if source.is_dir():
                        shutil.copytree(source, temporary / "data", dirs_exist_ok=False)
                    else:
                        (temporary / "data").mkdir()
                    receipt = {
                        "schema": "adaos.application.data_snapshot.v1",
                        "snapshot_ref": snapshot_ref,
                        "application_id": token,
                        "source_release_digest": source_release_digest,
                        "consistency_boundary": consistency_boundary,
                        "snapshot_digest": identity,
                        "file_count": len(records),
                        "size_bytes": total,
                        "files": records,
                        "created_at": utc_now(),
                        "status": "captured",
                    }
                    atomic_write_json(temporary / "receipt.json", receipt)
                    temporary.replace(target)
                except Exception:
                    shutil.rmtree(temporary, ignore_errors=True)
                    raise
            receipt = json.loads((target / "receipt.json").read_text(encoding="utf-8"))
        return dict(receipt)

    def restore(self, snapshot_ref: str) -> dict[str, Any]:
        parts = str(snapshot_ref or "").split(":")
        if len(parts) != 3 or parts[0] != "application-snapshot" or len(parts[2]) != 64:
            raise ApplicationDeploymentExecutorError("snapshot_ref is invalid")
        application_id = self._token(parts[1])
        snapshot = (self.snapshots_root / parts[2]).resolve()
        if (
            snapshot.parent != self.snapshots_root
            or not (snapshot / "receipt.json").is_file()
        ):
            raise ApplicationDeploymentExecutorError(
                "Application data snapshot is unavailable"
            )
        receipt = json.loads((snapshot / "receipt.json").read_text(encoding="utf-8"))
        source = snapshot / "data"
        observed, _ = self._inventory(source)
        if observed != receipt.get("files"):
            raise ApplicationDeploymentExecutorError(
                "Application data snapshot integrity check failed"
            )
        target = (self.data_root / application_id).resolve()
        backup = self.data_root / f".{application_id}.restore-{uuid.uuid4().hex}"
        temporary = self.data_root / f".{application_id}.tmp-{uuid.uuid4().hex}"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            shutil.copytree(source, temporary)
            try:
                if target.exists():
                    target.replace(backup)
                temporary.replace(target)
                shutil.rmtree(backup, ignore_errors=True)
            except Exception:
                shutil.rmtree(temporary, ignore_errors=True)
                if backup.exists() and not target.exists():
                    backup.replace(target)
                raise
        return {
            "schema": "adaos.application.data_restore.v1",
            "snapshot_ref": snapshot_ref,
            "application_id": application_id,
            "restored_release_digest": receipt["source_release_digest"],
            "snapshot_digest": receipt["snapshot_digest"],
            "status": "restored",
            "restored_at": utc_now(),
        }

    def delete_data(self, application_id: str) -> None:
        token = self._token(application_id)
        target = (self.data_root / token).resolve()
        if target.parent != self.data_root:
            raise ApplicationDeploymentExecutorError(
                "Application data path escaped authority root"
            )
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if target.exists():
                shutil.rmtree(target)


class ApplicationDeploymentExecutor:
    def __init__(
        self,
        *,
        runtime: ProjectDeploymentRuntime,
        state_dir: Path,
        workspace_root: Path | None = None,
    ) -> None:
        self.runtime = runtime
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.workspace_root = (
            Path(workspace_root).expanduser().resolve()
            if workspace_root is not None
            else None
        )
        self.snapshots = ApplicationDataSnapshotStore(self.state_dir)
        self.package_store = ContentAddressedPackageStore(
            self.state_dir / "artifact_pipeline" / "packages"
        )

    def ensure_verified_package(self, package: ArtifactPackageRef) -> None:
        """Materialize one immutable package for pre-activation evidence checks.

        Planning native CBS shared-component rebinding needs the candidate's
        canonical contracts before activation authority can change.  Reuse the
        deployment runtime's authenticated release transport and the same
        content-addressed store used by activation, and fail closed whenever
        the exact package cannot be fetched or verified.
        """

        if self.package_store.has(package.digest):
            verified = self.package_store.verify(package.digest)
        else:
            fetch = getattr(self.runtime.releases, "fetch_package", None)
            if not callable(fetch):
                raise FileNotFoundError(
                    f"package is not locally available: {package.digest}"
                )
            verified = self.package_store.put(
                fetch(package), expected_digest=package.digest
            )
        if verified.ref != package:
            raise ApplicationDeploymentExecutorError(
                f"verified package identity changed for {package.key}"
            )

    def release_packages(
        self, project_id: str, release_digest: str
    ) -> tuple[ArtifactPackageRef, ...]:
        """Return the authenticated immutable closure for one Project release.

        ApplicationRelease intentionally keeps resolved dependencies compact.
        Lifecycle planning still needs their complete package identities when
        it proves a native-CBS shared-runtime transition.  The deployment
        transport is the authority for that immutable closure; callers never
        supply paths or package metadata.
        """

        plan = self.runtime.releases.get_release(project_id, release_digest)
        if plan.release.release_digest != release_digest:
            raise ApplicationDeploymentExecutorError(
                "release package closure identity changed"
            )
        return tuple(plan.packages)

    def _native_cbs_admission(
        self, plan: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        """Admit an imported semantic release before changing runtime authority."""

        if str(plan.get("kind") or "") not in {"install", "update"}:
            return None
        application_id = str(plan.get("application_id") or "").strip()
        project_id = str(plan.get("legacy_project_id") or "").strip()
        release_digest = str(plan.get("release_digest") or "").strip()
        if not application_id or not project_id or not release_digest:
            return None

        from adaos.services.applications.cbs import ApplicationCBSService
        from adaos.services.applications.cbs_admission import (
            NativeApplicationCBSAdmissionError,
            NativeApplicationCBSAdmissionService,
        )
        from adaos.services.root.client import RootHttpError

        admissions = NativeApplicationCBSAdmissionService(self.state_dir)
        cbs = ApplicationCBSService(self.state_dir)
        source = cbs.inspect_requirement_source(
            f"application:{application_id}",
            project_release_digest=release_digest,
        )
        if source is None:
            for candidate in (
                f"scenario:{project_id}",
                f"project:{project_id}",
                f"skill:{project_id}",
            ):
                source = cbs.inspect_requirement_source(
                    candidate,
                    project_release_digest=release_digest,
                )
                if source is not None:
                    break
        if source is None:
            return admissions.find_by_project_release(
                release_digest,
                application_ref=f"application:{application_id}",
            )
        application_ref = str(source.get("application_ref") or "")
        current = admissions.find_by_project_release(
            release_digest,
            application_ref=application_ref,
        )
        if current is not None and isinstance(
            current.get("binding_instance_records"), list
        ):
            return current
        try:
            release_plan = self.runtime.releases.get_release(
                project_id, release_digest
            )
            for package in release_plan.packages:
                self.ensure_verified_package(package)
            subnet = str(plan.get("subnet_ref") or "subnet:local").removeprefix(
                "subnet:"
            )
            return admissions.admit(
                application_ref=application_ref,
                compilation=source,
                release_plan=release_plan,
                package_store=self.package_store,
                workspace_ref=f"workspace:{subnet or 'local'}",
                evidence_context={
                    "application_id": application_id,
                    "operation": str(plan.get("kind") or ""),
                    "source": "public_semantic_requirement_set",
                },
            )
        # Registry reads and package verification precede desired-state writes
        # and runtime activation. A rejected HTTP read is a failed admission,
        # rather than an unknown external deployment outcome.
        except (FileNotFoundError, OSError, ValueError, NativeApplicationCBSAdmissionError, RootHttpError) as exc:
            from adaos.services.capability_binding_state.catalog import PortableContractConflict

            return {
                "schema": "adaos.application.cbs_admission_failure.v1",
                "status": "failed",
                "reason": "native_cbs_admission_failed",
                "error_type": type(exc).__name__,
                "message": str(exc),
                **({"conflict": exc.to_dict()} if isinstance(exc, PortableContractConflict) else {}),
                "application_ref": application_ref,
                "project_release_digest": release_digest,
            }

    @staticmethod
    def _principal(actor_ref: str) -> DeploymentPrincipal:
        return DeploymentPrincipal.create(
            actor_ref=actor_ref,
            permissions={
                "project.deployment.manage",
                "project.deployment.inspect",
                "project.deployment.apply",
                "project.deployment.reconcile",
                "project.component.install.remote",
                "project.component.drain",
                "project.component.remove",
                "project.data.runtime.delete",
                "project.data.derived.delete",
            },
            approvals={
                "remote_install",
                "component_drain",
                "component_remove",
                "runtime_data_delete",
                "derived_data_delete",
            },
        )

    def deployment_snapshot(self, application_id: str) -> dict[str, Any] | None:
        """Return the current desired placement revision used for reviewed CAS."""

        deployment_id = f"application-deployment:{str(application_id or '').strip()}"
        try:
            return self.runtime.store.get_deployment(deployment_id).to_dict()
        except FileNotFoundError:
            return None

    def placement_options(
        self,
        application_id: str,
        component_ref: str,
        *,
        limit: int = 100,
    ) -> dict[str, object]:
        """Rank bounded eligible nodes for one reviewed component placement."""

        deployment_id = f"application-deployment:{str(application_id or '').strip()}"
        return self.runtime.recommend_nodes(
            deployment_id,
            str(component_ref or "").strip(),
            principal=self._principal("system:applications-read"),
            limit=max(1, min(int(limit), 100)),
        )

    def _desired(
        self, plan: Mapping[str, Any], *, status: str = "planned"
    ) -> tuple[ProjectDeployment, int, ProjectDeployment | None]:
        application_id = str(plan["application_id"])
        deployment_id = f"application-deployment:{application_id}"
        try:
            previous = self.runtime.store.get_deployment(deployment_id)
            expected_revision = previous.revision
            revision = previous.revision + 1
            created_at = previous.created_at
        except FileNotFoundError:
            previous = None
            expected_revision = 0
            revision = 1
            created_at = utc_now()
        operation_kind = str(plan.get("kind") or "")
        if operation_kind in {
            "relocate_component",
            "install_component",
            "remove_component",
        }:
            if previous is None:
                raise ApplicationDeploymentExecutorError(
                    "Application deployment is missing"
                )
            reviewed_revision = int(plan.get("expected_revision") or 0)
            if previous.revision != reviewed_revision:
                raise ApplicationDeploymentExecutorError(
                    "Application deployment revision changed after review: "
                    f"expected {reviewed_revision}, observed {previous.revision}"
                )
            change = plan.get("placement_change")
            if not isinstance(change, Mapping):
                raise ApplicationDeploymentExecutorError(
                    "Application placement plan is missing its reviewed change"
                )
            component_ref = str(change.get("component_ref") or "").strip()
            placements = list(previous.placements)
            index = next(
                (
                    offset
                    for offset, placement in enumerate(placements)
                    if placement.component_ref == component_ref
                ),
                None,
            )
            if index is None:
                raise ApplicationDeploymentExecutorError(
                    "Application component is absent from desired placement"
                )
            if operation_kind in {"relocate_component", "install_component"}:
                target_node_id = str(change.get("target_node_id") or "").strip()
                if not target_node_id:
                    raise ApplicationDeploymentExecutorError(
                        "Application relocation target is required"
                    )
                if (
                    operation_kind == "install_component"
                    and placements[index].mode != "disabled"
                ):
                    raise ApplicationDeploymentExecutorError(
                        "Application component is already installed"
                    )
                if (
                    operation_kind == "relocate_component"
                    and placements[index].mode == "disabled"
                ):
                    raise ApplicationDeploymentExecutorError(
                        "Disabled Application component must be installed before relocation"
                    )
                placements[index] = ComponentPlacementPolicy(
                    component_ref=component_ref,
                    mode="selected_nodes",
                    selected_node_ids=(target_node_id,),
                    required_capabilities=placements[index].required_capabilities,
                    required_labels=placements[index].required_labels,
                    required_capacity=placements[index].required_capacity,
                    min_instances=1,
                    max_instances=1,
                )
            else:
                active_placements = [
                    placement
                    for placement in placements
                    if placement.mode != "disabled"
                ]
                if len(active_placements) == 1:
                    raise ApplicationDeploymentExecutorError(
                        "The final Application component requires full Application removal"
                    )
                placements[index] = ComponentPlacementPolicy(
                    component_ref=component_ref,
                    mode="disabled",
                    min_instances=0,
                    max_instances=None,
                )
            desired = replace(
                previous,
                revision=previous.revision + 1,
                placements=tuple(placements),
                status=status,
                updated_at=utc_now(),
            )
            return desired, previous.revision, previous
        placements = tuple(
            ComponentPlacementPolicy(
                component_ref=str(item["component_ref"]),
                mode=(
                    "disabled"
                    if str(item.get("materialization") or "") == "reuse"
                    else "singleton"
                ),
                required_capabilities=(
                    ()
                    if str(item.get("materialization") or "") == "reuse"
                    else ("project.activate",)
                ),
                min_instances=(
                    0
                    if str(item.get("materialization") or "") == "reuse"
                    else 1
                ),
                max_instances=(
                    None
                    if str(item.get("materialization") or "") == "reuse"
                    else 1
                ),
            )
            for item in plan.get("components") or ()
        )
        if not placements and previous is not None:
            placements = previous.placements
        if not placements:
            raise ApplicationDeploymentExecutorError(
                "Application deployment has no components"
            )
        data_policy = str(plan.get("data_policy") or "retain")
        desired = ProjectDeployment(
            deployment_id=deployment_id,
            project_ref=f"project:{plan['legacy_project_id']}",
            release_digest=str(
                plan.get("release_digest")
                or (previous.release_digest if previous else "")
            ),
            subnet_id=str(plan["subnet_ref"]).split(":", 1)[-1],
            revision=revision,
            placements=placements,
            # Application releases own a closure of immutable component packages.
            # Advancing the ApplicationRelease must not reactivate a component
            # whose exact package digest is already healthy: the release identity
            # is composition provenance, while the package digest is runtime
            # materialization identity.  This is also what lets shared native CBS
            # providers survive consumer-release updates without needless churn.
            compatibility=DeploymentCompatibilityPolicy(allow_release_skew=True),
            rollout=RolloutPolicy(
                batch_size=1,
                max_unavailable=1,
                stop_on_failure=True,
                rollback_on_failure=True,
            ),
            retention=DataRetentionPolicy(
                runtime_data="delete"
                if data_policy in {"delete", "snapshot_then_delete"}
                else "retain",
                derived_data="delete"
                if data_policy in {"delete", "snapshot_then_delete"}
                else "retain",
                external_data="retain",
            ),
            status=status,
            created_at=created_at,
            updated_at=utc_now(),
        )
        return desired, expected_revision, previous

    def _restore_desired(
        self, previous: ProjectDeployment, *, actor_ref: str
    ) -> ProjectDeployment:
        current = self.runtime.store.get_deployment(previous.deployment_id)
        restored = replace(
            previous, revision=current.revision + 1, updated_at=utc_now()
        )
        self.runtime.define(
            restored,
            expected_revision=current.revision,
            principal=self._principal(actor_ref),
            reason="application_operation_rollback",
        )
        return restored

    def _rollback_applied_deployment(
        self,
        *,
        desired: ProjectDeployment,
        previous: ProjectDeployment | None,
        actor_ref: str,
        idempotency_key: str,
    ) -> Mapping[str, Any]:
        """Compensate a successful deployment whose final authority commit failed."""

        principal = self._principal(actor_ref)
        if previous is not None:
            rollback_desired = self._restore_desired(previous, actor_ref=actor_ref)
        else:
            current = self.runtime.store.get_deployment(desired.deployment_id)
            rollback_desired = replace(
                current,
                revision=current.revision + 1,
                status="removed",
                updated_at=utc_now(),
            )
            self.runtime.define(
                rollback_desired,
                expected_revision=current.revision,
                principal=principal,
                reason="application_native_cbs_activation_rollback",
            )
        rollback_plan = self.runtime.plan(
            rollback_desired.deployment_id, principal=principal
        )
        if rollback_plan.status == "blocked":
            raise ApplicationDeploymentExecutorError(
                "native CBS deployment compensation is blocked"
            )
        rollback = self.runtime.apply(
            str(rollback_plan.plan_digest),
            principal=principal,
            idempotency_key=f"application:{idempotency_key}:cbs-rollback",
        )
        if rollback.state != "succeeded":
            raise ApplicationDeploymentExecutorError(
                "native CBS deployment compensation did not complete"
            )
        return rollback.to_dict()

    def _activate_native_cbs_workspace(
        self,
        *,
        plan: Mapping[str, Any],
        admission: Mapping[str, Any],
        reconcile: bool = False,
    ) -> Mapping[str, Any] | None:
        application_id = str(plan.get("application_id") or "").strip()
        if self.workspace_root is None:
            raise ApplicationDeploymentExecutorError(
                "native CBS WorkspaceLock activation is not configured"
            )
        from adaos.services.applications.cbs_activation import (
            NativeApplicationCBSActivationService,
        )

        project_id = str(plan.get("legacy_project_id") or "").strip()
        release_digest = str(plan.get("release_digest") or "").strip()
        release_plan = self.runtime.releases.get_release(
            project_id, release_digest
        )
        service = NativeApplicationCBSActivationService(
            state_dir=self.state_dir,
            workspace_root=self.workspace_root,
            package_store=self.package_store,
            fetch_package=getattr(self.runtime.releases, "fetch_package", None),
        )
        apply = service.reconcile if reconcile else service.activate
        activation = apply(
            admission=admission,
            release_plan=release_plan,
            application_id=application_id,
            idempotency_key=str(plan["idempotency_key"]),
            actor_ref=str(plan.get("actor_ref") or "system:applications"),
        )
        return activation.to_dict()

    def native_cbs_workspace_status(
        self,
        application_id: str,
        release_digest: str,
    ) -> Mapping[str, Any]:
        """Return whether the exact installed Application owns workspace authority."""

        application = str(application_id or "").strip()
        release = str(release_digest or "").strip()
        if not application or not release:
            return {"current": False, "reason": "application_identity_incomplete"}
        if self.workspace_root is None:
            return {"current": False, "reason": "workspace_activation_unconfigured"}
        from adaos.services.applications.cbs_admission import (
            NativeApplicationCBSAdmissionService,
        )
        from adaos.services.applications.cbs_activation import (
            NativeApplicationCBSActivationService,
        )
        from adaos.services.applications.cbs import ApplicationCBSService

        application_ref = ApplicationCBSService(
            self.state_dir
        ).resolve_release_application_ref(application, project_release_digest=release)
        admission = NativeApplicationCBSAdmissionService(
            self.state_dir
        ).find_by_project_release(
            release,
            application_ref=application_ref,
        )
        if admission is None:
            return {"current": True, "reason": "compatibility_application"}
        return NativeApplicationCBSActivationService(
            state_dir=self.state_dir,
            workspace_root=self.workspace_root,
            package_store=self.package_store,
        ).current_status(
            application_ref=application_ref,
            project_release_digest=release,
            admission_digest=str(admission.get("admission_digest") or ""),
        )

    def reconcile_native_cbs_workspace(
        self,
        *,
        application_id: str,
        project_id: str,
        release_digest: str,
        actor_ref: str,
        subnet_ref: str,
        idempotency_key: str,
    ) -> Mapping[str, Any]:
        """Commit WorkspaceLock for an already healthy exact deployment."""

        application = str(application_id or "").strip()
        project = str(project_id or "").strip()
        release = str(release_digest or "").strip()
        admission = self._native_cbs_admission(
            {
                "kind": "update",
                "application_id": application,
                "legacy_project_id": project,
                "release_digest": release,
                "actor_ref": actor_ref,
                "subnet_ref": subnet_ref,
                "idempotency_key": idempotency_key,
            }
        )
        if not isinstance(admission, Mapping):
            return {"status": "compatibility_runtime", "changed": False}
        if str(admission.get("status") or "") != "admitted":
            raise ApplicationDeploymentExecutorError(
                "native CBS workspace reconciliation requires admitted resolution"
            )
        before = self.native_cbs_workspace_status(application, release)
        activated = self._activate_native_cbs_workspace(
            plan={
                "application_id": application,
                "legacy_project_id": project,
                "release_digest": release,
                "actor_ref": actor_ref,
                "idempotency_key": idempotency_key,
            },
            admission=admission,
            reconcile=True,
        )
        return {
            "status": "current" if before.get("current") is True else "reconciled",
            "changed": before.get("current") is not True,
            "before": dict(before),
            "activation": dict(activated or {}),
        }

    def __call__(self, plan: Mapping[str, Any]) -> Mapping[str, Any]:
        kind = str(plan.get("kind") or "")
        actor_ref = str(plan.get("actor_ref") or "application-core")
        principal = self._principal(actor_ref)
        snapshot_receipt: dict[str, Any] | None = None
        if kind == "remove":
            return self._remove(plan, principal=principal)
        if kind not in {
            "install",
            "update",
            "relocate_component",
            "install_component",
            "remove_component",
        }:
            raise ApplicationDeploymentExecutorError(
                "unsupported Application deployment operation"
            )
        cbs_admission = self._native_cbs_admission(plan)
        if cbs_admission is not None and str(
            cbs_admission.get("status") or ""
        ) != "admitted":
            return {
                "ok": False,
                "status": "failed",
                "reason": "native_cbs_admission_required",
                "cbs_admission": dict(cbs_admission),
                "snapshot_receipt": snapshot_receipt,
            }
        if kind == "update":
            snapshot = (
                plan.get("snapshot")
                if isinstance(plan.get("snapshot"), Mapping)
                else {}
            )
            snapshot_receipt = self.snapshots.create(
                str(plan["application_id"]),
                source_release_digest=str(snapshot.get("source_release_digest") or ""),
                consistency_boundary=str(
                    snapshot.get("consistency_boundary")
                    or "artifact_activation_transaction"
                ),
            )
        desired, expected_revision, previous = self._desired(plan)
        self.runtime.define(
            desired,
            expected_revision=expected_revision,
            principal=principal,
            reason=f"application_{kind}",
        )
        if (kind in {"install", "update"} and self.workspace_root is not None
                and self.runtime.can_activate_local_workspace(desired, principal=principal)):
            from .workspace_deployment import apply_local_workspace_deployment

            return apply_local_workspace_deployment(self, plan=plan, desired=desired, previous=previous,
                principal=principal, snapshot_receipt=snapshot_receipt, cbs_admission=cbs_admission)
        deployment_plan = self.runtime.plan(desired.deployment_id, principal=principal)
        if deployment_plan.status == "blocked":
            restore = (
                self.snapshots.restore(snapshot_receipt["snapshot_ref"])
                if snapshot_receipt is not None
                else None
            )
            if previous is not None:
                self._restore_desired(previous, actor_ref=actor_ref)
            return {
                "ok": False,
                "status": "failed",
                "reason": "deployment_plan_blocked",
                "warnings": list(deployment_plan.warnings),
                "snapshot_receipt": snapshot_receipt,
                "restore_receipt": restore,
            }
        operation = self.runtime.apply(
            str(deployment_plan.plan_digest),
            principal=principal,
            idempotency_key=f"application:{plan['idempotency_key']}",
        )
        if operation.state == "succeeded":
            cbs_workspace_activation = None
            if cbs_admission is not None:
                try:
                    cbs_workspace_activation = self._activate_native_cbs_workspace(
                        plan=plan,
                        admission=cbs_admission,
                    )
                except Exception as exc:
                    restore = (
                        self.snapshots.restore(snapshot_receipt["snapshot_ref"])
                        if snapshot_receipt is not None
                        else None
                    )
                    try:
                        compensation = self._rollback_applied_deployment(
                            desired=desired,
                            previous=previous,
                            actor_ref=actor_ref,
                            idempotency_key=str(plan["idempotency_key"]),
                        )
                    except Exception as rollback_exc:
                        return {
                            "ok": False,
                            "status": "unknown",
                            "reason": "native_cbs_workspace_activation_compensation_uncertain",
                            "error_type": type(exc).__name__,
                            "message": str(exc),
                            "compensation_error_type": type(rollback_exc).__name__,
                            "compensation_message": str(rollback_exc),
                            "deployment_operation": operation.to_dict(),
                            "snapshot_receipt": snapshot_receipt,
                            "restore_receipt": restore,
                            "cbs_admission": dict(cbs_admission),
                        }
                    return {
                        "ok": False,
                        "status": "failed",
                        "reason": "native_cbs_workspace_activation_failed",
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                        "deployment_operation": operation.to_dict(),
                        "deployment_compensation": compensation,
                        "snapshot_receipt": snapshot_receipt,
                        "restore_receipt": restore,
                        "cbs_admission": dict(cbs_admission),
                    }
            return {
                "ok": True,
                "status": "active",
                "deployment": desired.to_dict(),
                "deployment_plan": deployment_plan.to_dict(),
                "deployment_operation": operation.to_dict(),
                "snapshot_receipt": snapshot_receipt,
                "cbs_admission": (
                    dict(cbs_admission) if cbs_admission is not None else None
                ),
                "cbs_workspace_activation": cbs_workspace_activation,
            }
        if operation.uncertain or operation.state in {"uncertain", "partial"}:
            return {
                "ok": False,
                "status": "unknown",
                "reason": "deployment_outcome_uncertain",
                "deployment_operation": operation.to_dict(),
                "snapshot_receipt": snapshot_receipt,
            }
        restore = (
            self.snapshots.restore(snapshot_receipt["snapshot_ref"])
            if snapshot_receipt is not None
            else None
        )
        if previous is not None:
            self._restore_desired(previous, actor_ref=actor_ref)
        return {
            "ok": False,
            "status": "failed",
            "reason": "deployment_failed",
            "deployment_operation": operation.to_dict(),
            "snapshot_receipt": snapshot_receipt,
            "restore_receipt": restore,
        }

    def retire_workspace_release(
        self, plan: Mapping[str, Any], installation: ApplicationInstallation,
    ) -> Mapping[str, Any] | None:
        """Commit the local slot retirement after the deployment receipt is durable."""
        if self.workspace_root is None:
            return None
        from .cbs_activation import NativeApplicationCBSActivationService

        removal = plan.get("removal") or {}
        removable = {item["component_ref"]: item["package_digest"] for item in removal.get("components") or ()
                     if item["remove_package"] is True}
        return NativeApplicationCBSActivationService(
            state_dir=self.state_dir, workspace_root=self.workspace_root, package_store=self.package_store,
        ).retire_workspace_slot(
            application_id=installation.application_id, project_id=str(plan["legacy_project_id"]),
            release_digest=installation.installed_release_digest, removable_packages=removable,
        )

    def _remove(
        self, plan: Mapping[str, Any], *, principal: DeploymentPrincipal
    ) -> Mapping[str, Any]:
        deployment_id = (
            f"application-deployment:{str(plan.get('application_id') or '').strip()}"
        )
        try:
            self.runtime.store.get_deployment(deployment_id)
        except FileNotFoundError:
            # Compatibility installations adopted before ProjectDeployment
            # existed have an authoritative ApplicationInstallation but no
            # distributed desired-placement record.  There is consequently no
            # activation authority for this executor to drain or remove.  A
            # reviewed Application removal must still be able to retire that
            # installation; data handling remains explicit and bounded below.
            data_policy = str(plan.get("data_policy") or "retain")
            snapshot_receipt = None
            if data_policy == "snapshot_then_delete":
                snapshot_receipt = self.snapshots.create(
                    str(plan["application_id"]),
                    source_release_digest=str(plan.get("release_digest") or ""),
                    consistency_boundary="legacy_application_removal",
                )
                self.snapshots.delete_data(str(plan["application_id"]))
            elif data_policy == "delete":
                self.snapshots.delete_data(str(plan["application_id"]))
            return {
                "ok": True,
                "status": "removed",
                "deployment": None,
                "deployment_operations": [],
                "snapshot_receipt": snapshot_receipt,
                "compatibility_removal": "installation_without_project_deployment",
            }
        desired, _, previous = self._desired(plan, status="removing")
        if previous is None:
            raise ApplicationDeploymentExecutorError(
                "Application deployment is missing"
            )
        activations = []
        cursor = None
        while True:
            page = self.runtime.inspect(
                previous.deployment_id,
                principal=principal,
                activation_cursor=cursor,
                limit=200,
            )
            activations.extend(page.activations)
            if page.activation_cursor is None:
                break
            if page.activation_cursor == cursor or len(activations) > 10_000:
                raise ApplicationDeploymentExecutorError(
                    "Application activation inventory cannot be enumerated safely"
                )
            cursor = page.activation_cursor
        removal_policy = {
            str(item.get("component_ref") or ""): dict(item)
            for item in (plan.get("removal") or {}).get("components") or ()
            if isinstance(item, Mapping)
            and str(item.get("component_ref") or "").strip()
        }
        activations = [
            item
            for item in activations
            if removal_policy.get(item.component_ref, {}).get(
                "remove_package", True
            )
        ]
        globally_removable = {
            component_ref: str(policy.get("package_digest") or "")
            for component_ref, policy in removal_policy.items()
            if bool(policy.get("remove_package"))
        }
        if globally_removable:
            observed_ids = {item.activation_id for item in activations}
            global_cursor = None
            while True:
                page, next_cursor = self.runtime.store.list_activations(
                    cursor=global_cursor,
                    limit=200,
                )
                for activation in page:
                    if (
                        activation.activation_id not in observed_ids
                        and activation.component_ref in globally_removable
                        and activation.package_digest
                        == globally_removable[activation.component_ref]
                    ):
                        activations.append(activation)
                        observed_ids.add(activation.activation_id)
                if next_cursor is None:
                    break
                if next_cursor == global_cursor or len(observed_ids) > 10_000:
                    raise ApplicationDeploymentExecutorError(
                        "shared component activation inventory cannot be enumerated safely"
                    )
                global_cursor = next_cursor
        results = []
        for activation in activations:
            if activation.status in {"removed", "inactive"}:
                continue
            result = self.runtime.remove(
                activation.activation_id,
                principal=principal,
                idempotency_key=f"application:{plan['idempotency_key']}:{activation.activation_id}",
            )
            results.append(result.to_dict())
            if result.uncertain or result.state in {"uncertain", "partial"}:
                return {
                    "ok": False,
                    "status": "unknown",
                    "reason": "deployment_remove_uncertain",
                    "deployment_operations": results,
                }
            if result.state != "succeeded":
                return {
                    "ok": False,
                    "status": "failed",
                    "reason": "deployment_remove_failed",
                    "deployment_operations": results,
                }
        snapshot_receipt = None
        data_policy = str(plan.get("data_policy") or "retain")
        if data_policy == "snapshot_then_delete":
            snapshot_receipt = self.snapshots.create(
                str(plan["application_id"]),
                source_release_digest=previous.release_digest,
                consistency_boundary="application_remove",
            )
        if data_policy in {"delete", "snapshot_then_delete"}:
            self.snapshots.delete_data(str(plan["application_id"]))
        current = self.runtime.store.get_deployment(previous.deployment_id)
        removed = replace(
            current,
            revision=current.revision + 1,
            status="removed",
            updated_at=utc_now(),
        )
        self.runtime.define(
            removed,
            expected_revision=current.revision,
            principal=principal,
            reason="application_remove_completed",
        )
        return {
            "ok": True,
            "status": "removed",
            "deployment": removed.to_dict(),
            "deployment_operations": results,
            "snapshot_receipt": snapshot_receipt,
        }
