from __future__ import annotations

import hashlib
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Mapping, Sequence

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from adaos.domain.application import (
    Application,
    ApplicationInstallation,
    ApplicationOperation,
    ApplicationRelease,
    ApplicationSubscription,
    RuntimeSelection,
    SelectedRuntimeEdition,
    utc_now,
)
from adaos.domain.artifact_release import WorkspaceLock, canonical_payload_digest
from adaos.domain.application_access import (
    ApplicationPermissionProfile,
    access_profile_update_requires_review,
    classify_access_profile_diff,
    normalize_application_roles,
)
from adaos.services.artifact_pipeline.releases import normalize_version_spec
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.artifact_pipeline.trial_activation import (
    shared_skill_contract_fingerprint,
)
from adaos.services.mutation_lock import mutation_lock

from .lifecycle_contract import INSTALL_ACCESS_REVIEW_REASON
from .store import ApplicationStore, ApplicationStoreError, ReleaseAccessDeclarations
from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelSnapshot
from .read_observation import read_phase

if TYPE_CHECKING:
    from .registry_catalog import CatalogRuntimeSources


class ApplicationServiceError(RuntimeError):
    pass


class ApplicationPlanConflict(ApplicationServiceError):
    def __init__(self, conflicts: list[dict[str, Any]]) -> None:
        detail = "; ".join(f"{item['component_ref']} is used by {item['active_application_id']} "
                           "with another package" for item in conflicts)
        super().__init__("Activation blocked before changes: " + detail +
                         ". Publish a compatible Application release; the active shared component is retained.")
        self.conflicts = conflicts


ApplicationExecutor = Callable[[Mapping[str, Any]], Mapping[str, Any]]
ApplicationOperationPublisher = Callable[[Mapping[str, Any]], Any]

# Auto-update idempotency names the planning contract as well as the requested
# release. Bump this only when the same immutable update intent can produce a
# materially different reviewed plan (for example after adding native CBS
# rebinding evidence). Existing operations remain immutable audit records.
APPLICATION_OPERATION_PLANNER_REVISION = "resolved-dependency-cbs-rebinding-edition-cut.v5"
_OPERATION_LEASE_TIMEOUT = 900.0


def _require_authority(
    *,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    required_capability: str,
) -> dict[str, str]:
    actor = str(actor_ref or "").strip()
    subnet = str(subnet_ref or "").strip()
    granted = str(capability or "").strip()
    if not actor:
        raise ApplicationServiceError("actor_ref is required")
    if not subnet.startswith("subnet:"):
        raise ApplicationServiceError("subnet_ref must use subnet:<id>")
    accepted = {required_capability}
    if required_capability == "applications.plan":
        accepted.add("applications.trial.install")
    if granted not in accepted:
        raise ApplicationServiceError(f"{required_capability} capability is required")
    return {"actor_ref": actor, "subnet_ref": subnet, "capability": granted}


class ApplicationService:
    """Product-level Application lifecycle over Artifact/Deployment evidence."""

    def __init__(
        self,
        store: ApplicationStore,
        *,
        executor: ApplicationExecutor | None = None,
        operation_publisher: ApplicationOperationPublisher | None = None,
    ) -> None:
        self.store = store
        self.executor = executor
        self.operation_publisher = operation_publisher

    def _publish_operation(self, operation: ApplicationOperation) -> None:
        if self.operation_publisher is None:
            return
        self.operation_publisher(
            {
                "schema": "adaos.application.operation_notification.v1",
                "event_id": f"{operation.operation_id}:{operation.revision}",
                "application_id": operation.application_id,
                "operation_id": operation.operation_id,
                "operation_revision": operation.revision,
                "status": operation.status,
                "occurred_at": operation.updated_at,
                "operation": operation.to_dict(),
            }
        )

    def register(
        self, application: Application, *, expected_revision: int = 0
    ) -> Application:
        return self.store.save_application(
            application, expected_revision=expected_revision
        )

    def register_release(self, release: ApplicationRelease) -> ApplicationRelease:
        return self.store.put_release(release)

    def _application_is_present(self, application_id: str) -> bool:
        try:
            installation = self.store.get_installation(application_id)
        except FileNotFoundError:
            installation = None
        if installation is not None and installation.status != "removed":
            return True
        return self.store.read_application_runtime_channel(application_id).selected_edition is not None

    def _present_managed_projects(
        self, owner_application_id: str
    ) -> tuple[Application, ...]:
        return tuple(
            item
            for item in self.store.list_managed_applications(owner_application_id, authority_only=True)
            if self._application_is_present(item.application_id)
        )

    def _assert_management_preconditions(
        self, application: Application, operation_kind: str
    ) -> None:
        if application.kind == "project":
            if operation_kind == "select_track":
                raise ApplicationServiceError(
                    "managed Project update track is controlled by its owner Application"
                )
            if operation_kind == "install" and not self._application_is_present(
                str(application.owner_application_id)
            ):
                raise ApplicationServiceError(
                    "managed Project requires its owner Application to be installed or selected"
                )
        if application.kind == "application" and operation_kind == "remove":
            present_projects = self._present_managed_projects(
                application.application_id
            )
            if present_projects:
                project_ids = ", ".join(
                    item.application_id for item in present_projects
                )
                raise ApplicationServiceError(
                    "owner Application cannot be removed while managed Projects are active: "
                    + project_ids
                )

    def _local_install_owner(self, subnet: str) -> str | None:
        from adaos.services.agent_context import get_ctx
        from adaos.services.personalization_runtime import current_subnet_id, current_user_id

        try:
            ctx = get_ctx()
        except RuntimeError:
            return None
        owner = getattr(ctx, "authority_context", None) or ctx
        state = getattr(ctx, "authority_state_dir", None) or owner.paths.state_dir()
        local_subnet = (
            getattr(getattr(owner, "config", None), "subnet_id_value", None) or current_subnet_id(owner)
        )
        if (
            Path(state).resolve() != self.store.state_dir.resolve()
            or str(local_subnet).removeprefix("subnet:") != subnet
        ):
            return None
        return f"user:{current_user_id(owner)}"

    def ensure_install_access(
        self,
        application_id: str,
        *,
        release_digest: str,
        subnet_ref: str,
        issuer_ref: str,
        reviewed_permissions: Iterable[str] = (),
    ) -> dict[str, Any]:
        """Materialize permissions accepted at the install approval boundary.

        ``grant_on_install`` declarations are safe for unattended/system
        reconciliation.  An authenticated user applying an exact reviewed
        plan has also explicitly accepted that plan's permission review, so
        its bounded permission set is durable for that user and release.
        Runtime pending actions remain responsible for permissions outside
        that reviewed set.
        """

        release = self.store.get_release(application_id, release_digest)
        return self._ensure_install_access(release, subnet_ref=subnet_ref, issuer_ref=issuer_ref,
                                           reviewed_permissions=reviewed_permissions)

    def _ensure_install_access(self, release: ApplicationRelease, *, subnet_ref: str, issuer_ref: str,
                               reviewed_permissions: Iterable[str]) -> dict[str, Any]:
        application_id, release_digest = release.application_id, release.release_digest
        declarations = (
            *release.permission_profile.required,
            *release.permission_profile.optional,
        )
        install_permissions = {
            item.permission_id
            for item in release.permission_profile.required
            if item.approval_policy == "grant_on_install"
        }
        reviewed = {
            str(item or "").strip().lower()
            for item in reviewed_permissions
            if str(item or "").strip()
        }
        declared = set(release.permission_profile.flat_permissions)
        if not reviewed.issubset(declared):
            raise ApplicationServiceError(
                "reviewed install permissions are not declared by the release"
            )
        issuer = str(issuer_ref or "").strip()
        subnet = str(subnet_ref or "").strip().removeprefix("subnet:")
        if not subnet:
            raise ApplicationServiceError(
                "subnet_ref is required for install-time Application access"
            )
        human_review = issuer.startswith("user:")
        local_owner = self._local_install_owner(subnet) if not human_review and install_permissions else None
        subject_ref = issuer if human_review else local_owner or f"user:{subnet}"
        def reusable_install_grants():
            return tuple(
                grant for grant in self.store.list_application_access_grants(application_id, subject_ref=subject_ref)
                if grant.runtime_root_ref == "workspace" and not grant.partition_scope and not grant.resource_scope
                and grant.expires_at is None and not grant.constraints.get("intent_digest")
                and not grant.constraints.get("session_bound") and not grant.constraints.get("holder_ref")
                and not grant.constraints.get("webspace_id") and not grant.constraints.get("device_ref")
                and not grant.constraints.get("session_ref")
            )

        if local_owner is not None:
            # Automation can install opt-in defaults for this node's owner.
            # Its review cannot approve a sensitive permission.
            install_permissions.difference_update(item.permission_id for item in declarations if item.sensitive)
        subject_grants = ()
        if human_review:
            install_permissions.update(reviewed)
            # Updating an unchanged permission profile must not revoke the
            # user's already-reviewed authority merely because the update UI
            # only asks about the delta. Carry the prior ceiling forward, but
            # never beyond permissions declared by the target release.
            subject_grants = reusable_install_grants()
            for prior in subject_grants:
                if prior.status == "active":
                    install_permissions.update(
                        set(prior.permission_ceiling).intersection(declared)
                    )
        permissions = tuple(sorted(install_permissions))
        result = {
            "schema": "adaos.application.install_access.v1",
            "application_id": application_id,
            "release_digest": release_digest,
            "permissions": list(permissions),
        }
        if not permissions:
            return {**result, "status": "not_required"}
        owner_roles = tuple(
            sorted(
                role.role_id
                for role in release.application_roles
                if role.default_for.get("owner") == role.role_id
            )
        )
        result["application_roles"] = list(owner_roles)
        if not human_review:
            subject_grants = reusable_install_grants()
        profile_digest = release.permission_profile.digest
        if local_owner is not None and subject_grants:
            # Use the same current grant as runtime access. In particular, a
            # later unattended update must not reissue an owner's revoked grant.
            current_grant = next(
                (grant for grant in subject_grants if grant.reviewed_permission_profile_digest == profile_digest),
                subject_grants[0],
            )
            subject_grants = (current_grant,)
        for grant in subject_grants:
            if (
                grant.status == "active"
                and grant.reviewed_permission_profile_digest == profile_digest
                and set(permissions).issubset(grant.permission_ceiling)
                and set(owner_roles).issubset(grant.application_roles)
                and (local_owner is None or not set(permissions).intersection(grant.explicit_denies))
            ):
                return {**result, "status": "ready", "grant": grant.to_dict(), "created": False}
        if local_owner is not None and subject_grants:
            return {**result, "status": "review_required", "reason": INSTALL_ACCESS_REVIEW_REASON}

        from .access import ApplicationAccessService

        grant = ApplicationAccessService(self).grant_access(
            application_id,
            release_digest=release_digest,
            subject_ref=subject_ref,
            application_roles=owner_roles,
            permission_ceiling=permissions,
            issuer_ref=str(issuer_ref or "system:application-install"),
            idempotency_key=f"grant-on-install:{release_digest}",
            constraints={
                "subject_kind": "user",
                "platform_role": "owner",
                "profile_binding": True,
                "session_bound": False,
                "durable_approvals": True,
                "provisioned_by": "application_install",
            },
        )
        return {
            **result,
            "status": "ready",
            "grant": grant.to_dict(),
            "created": True,
        }

    def reconcile_workspace_installation(
        self, application_id: str, release_digest: str, workspace_lock: WorkspaceLock
    ) -> ApplicationInstallation:
        """Adopt a native publication only after its exact closure is active."""
        application = self.store.get_application(application_id)
        release = self.store.get_release(application_id, release_digest)
        packages = {item.key: item.digest for item in workspace_lock.components}
        if not any(
            slot.project_id == application.legacy_project_id
            and slot.release_digest == release_digest
            for slot in workspace_lock.slots
        ):
            raise ApplicationServiceError(
                "Workspace does not contain this exact Application release"
            )
        if any(
            packages.get(item.key) != item.digest
            for item in release.project_release.components
        ):
            raise ApplicationServiceError(
                "Workspace Application package closure differs from the release"
            )
        if any(
            packages.get(item.key) != item.package_digest
            for item in release.project_release.resolved_dependencies
        ):
            raise ApplicationServiceError(
                "Workspace Application dependency closure differs from the release"
            )
        refs = tuple(self._release_components(release))
        shared_project_bindings = self._release_shared_project_bindings(release)
        try:
            current = self.store.get_installation(application_id)
        except FileNotFoundError:
            current = None
        if (
            current
            and current.status == "active"
            and current.installed_release_digest == release_digest
            and current.component_refs == refs
            and current.shared_project_bindings == shared_project_bindings
        ):
            return current
        if current and current.status not in {"active", "removed"}:
            raise ApplicationServiceError(
                "Resolve the in-progress Application installation first"
            )
        value = (
            replace(
                current,
                installed_release_digest=release_digest,
                component_refs=refs,
                shared_project_bindings=shared_project_bindings,
                status="active",
                revision=current.revision + 1,
                updated_at=utc_now(),
            )
            if current
            else ApplicationInstallation(
                installation_id=f"installation:{application_id}",
                application_id=application_id,
                installed_release_digest=release_digest,
                component_refs=refs,
                shared_project_bindings=shared_project_bindings,
                data_policy="retain",
                status="active",
                revision=1,
            )
        )
        return self.store.save_installation(
            value, expected_revision=current.revision if current else 0
        )

    def list_releases(self, application_id: str, *, require_addressed: bool = False) -> list[dict[str, Any]]:
        from .development import ApplicationDevelopmentCoordinator
        from .release_notes import publication_notes
        application = self.store.get_application(application_id)
        notes = publication_notes(ApplicationDevelopmentCoordinator(
            self.store.state_dir, require_addressed=require_addressed).list(
            application_id, actions=("publish_to_registry", "publish_stable_source", "publish_prerelease"),
            statuses=("succeeded",)),
            application_id=application_id, publisher_ref=application.publisher_ref)
        channels = self.store.get_channels(application_id).get("channels") or {}
        return [
            {
                **release.to_dict(),
                "release_notes": notes.get(release.release_digest) or None,
                "notes_status": "available" if notes.get(release.release_digest) else "missing",
                "channels": [
                    name
                    for name, digest in channels.items()
                    if digest == release.release_digest
                ],
            }
            for release in self.store.list_releases(application_id)
        ]

    def move_channel(
        self,
        application_id: str,
        channel: str,
        release_digest: str,
        *,
        publisher_ref: str,
        expected_release_digest: str | None,
    ) -> dict[str, Any]:
        application = self.store.get_application(application_id)
        if application.publisher_ref != publisher_ref:
            raise ApplicationServiceError(
                "only the Application publisher may move channels"
            )
        release = self.store.get_release(application_id, release_digest)
        if release.publisher_ref != publisher_ref:
            raise ApplicationServiceError("release publisher does not own Application")
        channels = self.store.get_channels(application_id).get("channels") or {}
        channel_id = str(channel or "").strip().lower()
        if channel_id == "prerelease" and not channels.get("stable"):
            raise ApplicationServiceError(
                "public prerelease requires an existing stable release"
            )
        if channel_id == "stable" and channels.get("stable") and application.visibility == "public":
            if channels.get("prerelease") != release_digest:
                raise ApplicationServiceError(
                    "later stable must promote the exact current prerelease digest"
                )
        updated = self.store.set_channel(
            application_id,
            channel_id,
            release_digest,
            expected_release_digest=expected_release_digest,
        )
        if (
            channel_id == "stable"
            and updated.get("channels", {}).get("prerelease") == release_digest
        ):
            updated = self.store.set_channel(
                application_id,
                "prerelease",
                None,
                expected_release_digest=release_digest,
            )
        return updated

    def set_subscription(
        self,
        application_id: str,
        *,
        update_track: str,
        update_policy: str,
        paused: bool,
        expected_revision: int,
        observed_release_digest: str | None = None,
        pinned_release_digest: str | None = None,
    ) -> ApplicationSubscription:
        try:
            current = self.store.get_subscription(application_id)
        except FileNotFoundError:
            current = None
        if (current.revision if current else 0) != expected_revision:
            from .store import ApplicationRevisionConflict

            raise ApplicationRevisionConflict(
                expected=expected_revision, observed=current.revision if current else 0
            )
        value = ApplicationSubscription(
            application_id=application_id,
            update_track=update_track,  # type: ignore[arg-type]
            update_policy=update_policy,  # type: ignore[arg-type]
            observed_release_digest=observed_release_digest,
            pinned_release_digest=pinned_release_digest,
            paused=paused,
            revision=expected_revision + 1,
        )
        return self.store.save_subscription(value, expected_revision=expected_revision)

    def effective_release(
        self,
        application_id: str,
        *,
        subscriber_subnet_ref: str | None = None,
        include_release: bool = True,
    ) -> dict[str, Any]:
        channels = dict(self.store.get_channels(application_id).get("channels") or {})
        try:
            subscription = self.store.get_subscription(application_id)
        except FileNotFoundError:
            subscription = None
        return self._effective_release_from_state(
            application_id,
            channels=channels,
            subscription=subscription,
            subscriber_subnet_ref=subscriber_subnet_ref,
            include_release=include_release,
        )

    def _effective_release_from_state(
        self,
        application_id: str,
        *,
        channels: Mapping[str, Any],
        subscription: ApplicationSubscription | None,
        subscriber_subnet_ref: str | None,
        include_release: bool,
    ) -> dict[str, Any]:
        """Resolve a release from one already-consistent aggregate snapshot."""

        if subscription is None:
            subscription = ApplicationSubscription(
                application_id=application_id,
                update_track="stable",
                update_policy="auto_compatible",
                revision=1,
            )
        if (
            subscription.update_policy == "pinned"
            and subscription.pinned_release_digest
        ):
            digest = subscription.pinned_release_digest
            effective_channel = "pinned"
        elif subscription.update_track == "prerelease" and channels.get("prerelease"):
            digest = str(channels["prerelease"])
            effective_channel = "prerelease"
        else:
            digest = str(channels.get("stable") or "")
            effective_channel = "stable"
        if not digest:
            return {
                "application_id": application_id,
                "update_track": subscription.update_track,
                "effective_channel": None,
                "release_digest": None,
                "reason": "channel_unavailable",
            }
        rollout = None
        if effective_channel == "prerelease":
            from .rollout import ApplicationRolloutService

            rollout = ApplicationRolloutService(self).assignment(
                application_id,
                digest,
                subscriber_subnet_ref=subscriber_subnet_ref,
            )
            if not rollout["eligible"]:
                digest = str(channels.get("stable") or "")
                effective_channel = "stable" if digest else None
        if not digest:
            return {
                "application_id": application_id,
                "update_track": subscription.update_track,
                "effective_channel": None,
                "release_digest": None,
                "reason": "rollout_not_eligible",
                "rollout": rollout,
            }
        result = {
            "application_id": application_id,
            "update_track": subscription.update_track,
            "effective_channel": effective_channel,
            "release_digest": digest,
            "reason": "resolved"
            if rollout is None or rollout["eligible"]
            else "stable_rollout_fallback",
            "rollout": rollout,
        }
        if include_release:
            result["release"] = self.store.get_release(application_id, digest).to_dict()
        return result

    def _update_offer(self, application_id, *, channels, subscription, installation,
                      subscriber_subnet_ref, effective, release_summary_reader=None):
        """Availability is independent of permission to install automatically.

        A pin keeps the effective runtime unchanged. It must not claim that an
        older installed release is the latest release on the followed track.
        """
        offer = effective
        if subscription and subscription.update_policy == "pinned":
            following = replace(subscription, update_policy="auto_compatible", pinned_release_digest=None)
            offer = self._effective_release_from_state(application_id, channels=channels,
                subscription=following, subscriber_subnet_ref=subscriber_subnet_ref, include_release=False)
        digest = offer.get("release_digest")
        available = bool(installation and digest and digest != installation.installed_release_digest)
        if available and subscription and subscription.update_policy == "pinned":
            reader = release_summary_reader or self.store.get_release_summary
            offered = reader(application_id, digest)
            installed = reader(application_id, installation.installed_release_digest)
            available = Version(offered["version"]) > Version(installed["version"])
        return {**{key: offer.get(key) for key in (
            "application_id", "update_track", "effective_channel", "release_digest", "reason")},
            "available": available}

    def select_runtime(
        self,
        *,
        webspace_id: str,
        application_id: str,
        source: str,
        release_digest: str,
        runtime_root_ref: str,
        expected_revision: int,
        actor_ref: str,
        subnet_ref: str,
        capability: str,
        expected_channel: Mapping[str, Any] | None = None,
    ) -> RuntimeSelection:
        _require_authority(
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability=capability,
            required_capability="applications.apply",
        )
        self.store.get_release(application_id, release_digest)
        try:
            current = self.store.get_runtime_selection(webspace_id, application_id)
        except FileNotFoundError:
            current = None
        observed_revision = current.revision if current is not None else 0
        if observed_revision != expected_revision:
            from .store import ApplicationRevisionConflict

            raise ApplicationRevisionConflict(
                expected=expected_revision, observed=observed_revision
            )
        if current is None:
            value = RuntimeSelection(
                webspace_id=webspace_id,
                application_id=application_id,
                source=source,  # type: ignore[arg-type]
                release_digest=release_digest,
                runtime_root_ref=runtime_root_ref,
                revision=1,
            )
        else:
            value = current.advance(
                expected_revision=expected_revision,
                source=source,
                release_digest=release_digest,
                runtime_root_ref=runtime_root_ref,
            )
        return self.store.save_runtime_selection(
            value, expected_revision=expected_revision,
            **({"expected_channel": expected_channel} if expected_channel is not None else {}),
        )

    def reconcile_installed_runtime_edition(
        self, application_id: str, release_digest: str, *,
        expected_channel: Mapping[str, Any], actor_ref: str, subnet_ref: str,
        allow_exact_trial_transition: bool = False,
    ) -> SelectedRuntimeEdition:
        """Reconcile verified installed code to an existing logical edition."""
        _require_authority(actor_ref=actor_ref, subnet_ref=subnet_ref,
                           capability="applications.apply", required_capability="applications.apply")
        self.store.get_release(application_id, release_digest)
        installed = self.store.get_installation(application_id)
        if installed.status != "active" or installed.installed_release_digest != release_digest:
            raise ApplicationServiceError("Exact installed release required for edition reconciliation")
        cut = self.store.read_application_runtime_channel(application_id)
        current = cut.selected_edition
        if cut.review_payload() != dict(expected_channel) or current is None:
            raise ApplicationServiceError("Application channel changed before edition reconciliation")
        if current.source != "stable_installation" and not (
                allow_exact_trial_transition and current.release_digest == release_digest
                and current.runtime_root_ref.startswith("trial:")):
            raise ApplicationServiceError("Retained Trial requires its reviewed lifecycle cutover")
        changed = (current.source, current.runtime_root_ref, current.release_digest) != (
            "stable_installation", "workspace", release_digest)
        value = SelectedRuntimeEdition(application_id, "stable_installation", release_digest, "workspace",
                                       cut.edition_revision + int(changed))
        return self.store.save_installed_runtime_edition(value, expected=cut,
            expected_installation_revision=installed.revision)

    @staticmethod
    def _native_admission_status(
        *,
        application_id: str,
        release_digest: str,
        admission: Mapping[str, Any] | None,
    ) -> tuple[bool, str]:
        """Qualify one exact Application admission for runtime activation.

        Prototype/Scenario admissions intentionally remain on the compatibility
        lifecycle.  An Application admission, on the other hand, is an
        activation precondition and must be complete rather than being treated
        as a best-effort hint returned by the deployment provider.
        """

        if not isinstance(admission, Mapping):
            return False, "admission_absent"
        expected_ref = f"application:{application_id}"
        observed_ref = str(admission.get("application_ref") or "").strip()
        if observed_ref != expected_ref:
            return False, "compatibility_admission"
        if str(admission.get("status") or "") != "admitted":
            raise ApplicationServiceError("native CBS admission is not admitted")
        if str(admission.get("project_release_digest") or "") != release_digest:
            raise ApplicationServiceError(
                "native CBS admission does not match the installed release"
            )
        admission_digest = str(admission.get("admission_digest") or "")
        if not admission_digest.startswith("sha256:"):
            raise ApplicationServiceError(
                "native CBS admission has no immutable digest"
            )
        try:
            total = int(admission.get("requirements_total"))
            resolved = int(admission.get("requirements_resolved"))
        except (TypeError, ValueError) as exc:
            raise ApplicationServiceError(
                "native CBS admission requirement counts are invalid"
            ) from exc
        resolutions = [
            dict(item)
            for item in admission.get("resolutions") or ()
            if isinstance(item, Mapping)
        ]
        plans = [
            dict(item)
            for item in admission.get("plans") or ()
            if isinstance(item, Mapping)
        ]
        if (
            total <= 0
            or resolved != total
            or len(resolutions) != total
            or len(plans) != total
        ):
            raise ApplicationServiceError("native CBS admission is incomplete")
        resolution_identities = {
            (
                str(item.get("resolution_ref") or ""),
                str(item.get("resolution_digest") or ""),
            )
            for item in resolutions
            if str(item.get("project_release_digest") or "") == release_digest
        }
        planned_identities = {
            (
                str(item.get("application_resolution_ref") or ""),
                str(item.get("application_resolution_digest") or ""),
            )
            for item in plans
        }
        if (
            len(resolution_identities) != total
            or resolution_identities != planned_identities
            or any(not ref or not digest for ref, digest in resolution_identities)
        ):
            raise ApplicationServiceError(
                "native CBS admission resolution plans are not exact"
            )
        return True, "native_application_admission"

    def _activate_native_runtime(
        self,
        *,
        application_id: str,
        release_digest: str,
        admission: Mapping[str, Any] | None,
        runtime_target: Mapping[str, Any],
        actor_ref: str,
        subnet_ref: str,
        workspace_activation: Mapping[str, Any] | None = None,
        expected_channel: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        native, reason = self._native_admission_status(
            application_id=application_id,
            release_digest=release_digest,
            admission=admission,
        )
        authority_digest = admission.get("admission_digest") if admission else None
        if not native and workspace_activation is not None:
            # Legacy Scenario admissions do not prove native CBS admission.
            # A completed local Artifact transaction does independently prove
            # the exact reviewed Workspace package authority. Do not leave an
            # old selection pointing at files that this transaction replaced.
            from adaos.domain.artifact_release import WorkspaceLock

            lock = WorkspaceLock.from_mapping(workspace_activation.get("workspace_lock") or {})
            release = self.store.get_release(application_id, release_digest)
            installed = self.store.get_installation(application_id)
            packages = {package.key: package for package in lock.components}
            if (workspace_activation.get("status") != "completed"
                    or workspace_activation.get("release_digest") != release_digest
                    or installed.status != "active"
                    or installed.installed_release_digest != release_digest
                    or not any(slot.project_id == release.project_release.project_id
                               and slot.release_digest == release_digest for slot in lock.slots)
                    or any(packages.get(package.key) != package for package in release.project_release.components)):
                raise ApplicationServiceError("exact completed Workspace activation is required")
            native = True
            authority_digest = lock.to_dict()["lock_digest"]
        target_kind = str(runtime_target.get("kind") or "placement")
        cut = self.store.read_application_runtime_channel(application_id)
        edition = cut.selected_edition
        if target_kind == "preserve_edition":
            if expected_channel is None or cut.review_payload() != dict(expected_channel) or edition is None:
                raise ApplicationServiceError("Selected edition changed during baseline restoration")
            return {"status": "selected_edition_preserved", "changed": False,
                    "admission_digest": authority_digest, "selected_edition": edition.to_dict()}
        if not native:
            if expected_channel is not None and cut.review_payload() != dict(expected_channel):
                raise ApplicationServiceError("Application channel changed after installation review")
            return {
                "status": "compatibility_runtime",
                "changed": False,
                "reason": reason,
            }
        webspace_id = str(runtime_target.get("webspace_id") or "").strip()
        source = str(runtime_target.get("source") or "")
        runtime_root_ref = str(runtime_target.get("runtime_root_ref") or "")
        try:
            expected_revision = int(runtime_target.get("expected_revision"))
        except (TypeError, ValueError) as exc:
            raise ApplicationServiceError(
                "native CBS runtime target revision is invalid"
            ) from exc
        if (
            target_kind not in {"placement", "edition"}
            or (target_kind == "placement" and not webspace_id)
            or source != "stable_installation"
            or runtime_root_ref != "workspace"
        ):
            raise ApplicationServiceError("native CBS runtime target is invalid")
        if target_kind == "edition":
            if edition is None:
                raise ApplicationServiceError("Reviewed selected edition is no longer present")
            requested = str(runtime_target.get("requested_webspace_id") or "")
            if (edition.source, edition.release_digest, edition.runtime_root_ref) == (
                    "stable_installation", release_digest, "workspace"):
                placement = cut.placement(requested) if requested else None
                return {"status": "current", "changed": False, "admission_digest": authority_digest,
                        "selected_edition": edition.to_dict(), "selection": placement.to_dict() if placement else None}
            if (expected_channel is None or cut.review_payload() != dict(expected_channel)
                    or edition.revision != expected_revision):
                raise ApplicationServiceError("native CBS runtime target changed after plan review")
            edition = self.reconcile_installed_runtime_edition(application_id, release_digest,
                expected_channel=expected_channel, actor_ref=actor_ref, subnet_ref=subnet_ref,
                allow_exact_trial_transition=runtime_target.get("allow_exact_trial_transition") is True)
            after = self.store.read_application_runtime_channel(application_id)
            if after.selected_edition != edition:
                raise ApplicationServiceError("Installed edition changed after reconciliation")
            placement = after.placement(requested) if requested else None
            return {"status": "activated", "changed": True, "admission_digest": authority_digest,
                    "selected_edition": edition.to_dict(), "selection": placement.to_dict() if placement else None}
        current = cut.placement(webspace_id)
        if (
            current is not None
            and current.source == "stable_installation"
            and current.release_digest == release_digest
            and current.runtime_root_ref == "workspace"
        ):
            return {
                "status": "current",
                "changed": False,
                "admission_digest": authority_digest,
                "selection": current.to_dict(),
            }
        observed_revision = current.revision if current is not None else 0
        if (observed_revision != expected_revision
                or (expected_channel is not None and cut.review_payload() != dict(expected_channel))
                or (expected_channel is None and edition is not None and not cut.placements)):
            raise ApplicationServiceError(
                "native CBS runtime target changed after plan review"
            )
        selected = self.select_runtime(
            webspace_id=webspace_id,
            application_id=application_id,
            source="stable_installation",
            release_digest=release_digest,
            runtime_root_ref="workspace",
            expected_revision=expected_revision,
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability="applications.apply",
            expected_channel=expected_channel,
        )
        return {
            "status": "activated",
            "changed": True,
            "admission_digest": authority_digest,
            "selection": selected.to_dict(),
        }

    def reconcile_native_runtime_selection(
        self,
        *,
        application_id: str,
        release_digest: str,
        admission: Mapping[str, Any] | None,
        webspace_id: str = "desktop",
        actor_ref: str,
        subnet_ref: str,
        allow_exact_trial_transition: bool = False,
        expected_channel: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Adopt an already installed exact native release without overriding Trial."""

        installation = self.store.get_installation(application_id)
        if (
            installation.status != "active"
            or installation.installed_release_digest != release_digest
        ):
            return {"status": "not_current", "changed": False}
        cut = self.store.read_application_runtime_channel(application_id)
        current = cut.selected_edition
        if expected_channel is not None and cut.review_payload() != dict(expected_channel):
            raise ApplicationServiceError("Application channel changed before native reconciliation")
        if current is not None and current.source != "stable_installation":
            if not (
                allow_exact_trial_transition
                and current.release_digest == release_digest
                and current.runtime_root_ref.startswith("trial:")
            ):
                return {
                    "status": "trial_active",
                    "changed": False,
                    "selected_edition": current.to_dict(),
                    "selection": cut.placement(webspace_id).to_dict() if cut.placement(webspace_id) else None,
                }
        return self._activate_native_runtime(
            application_id=application_id,
            release_digest=release_digest,
            admission=admission,
            runtime_target={
                "kind": "edition" if current else "placement",
                "webspace_id": None if current else webspace_id,
                "requested_webspace_id": webspace_id,
                "source": "stable_installation",
                "runtime_root_ref": "workspace",
                "expected_revision": current.revision if current is not None else 0,
                "allow_exact_trial_transition": allow_exact_trial_transition,
            },
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            expected_channel=cut.review_payload(),
        )

    def reconcile_runtime_selection(
        self,
        webspace_id: str,
        application_id: str,
        *,
        runtime_root_exists: Callable[[str], bool],
        rematerialize: Callable[[RuntimeSelection], Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        selection = self.store.get_runtime_selection(webspace_id, application_id)
        if runtime_root_exists(selection.runtime_root_ref):
            return {
                "status": "ready",
                "selection": selection.to_dict(),
                "repaired": False,
            }
        if rematerialize is None:
            return {
                "status": "missing_runtime_root",
                "selection": selection.to_dict(),
                "repaired": False,
                "recovery_reason": "immutable_release_rematerialization_required",
            }
        result = dict(rematerialize(selection))
        if not runtime_root_exists(selection.runtime_root_ref):
            return {
                "status": "recovery_failed",
                "selection": selection.to_dict(),
                "repaired": False,
                "result": result,
            }
        return {
            "status": "ready",
            "selection": selection.to_dict(),
            "repaired": True,
            "result": result,
        }

    def _installed_component_owners(self, component_refs: frozenset[str]) -> tuple[ApplicationInstallation, ...]:
        if not component_refs:
            return ()
        installations = self.store.addressed_component_installations(component_refs)
        if installations is None:
            return self.store.list_installations()
        return installations

    def _other_component_installations(
        self, application_id: str, components: Sequence[Mapping[str, Any]],
    ) -> tuple[ApplicationInstallation, ...]:
        refs = frozenset(item["component_ref"] for item in components)
        return tuple(
            installation for installation in self._installed_component_owners(refs)
            if installation.application_id != application_id and installation.status != "removed"
        )

    def component_references(self, *, component_refs: Iterable[str] | None = None) -> dict[str, Any]:
        requested = frozenset(component_refs) if component_refs is not None else None
        installations = (self.store.list_installations() if requested is None
                         else self._installed_component_owners(requested))
        references: dict[str, list[dict[str, Any]]] = {}
        for installation in installations:
            if installation.status == "removed":
                continue
            for component in installation.component_refs:
                key = str(component["component_ref"])
                if requested is not None and key not in requested:
                    continue
                references.setdefault(key, []).append(
                    {
                        "application_id": installation.application_id,
                        "installation_id": installation.installation_id,
                        "package_digest": component["package_digest"],
                        "lifecycle": component["lifecycle"],
                        "active_runtime_leases": list(
                            installation.active_runtime_leases
                        ),
                        "rollback_holds": list(installation.rollback_holds),
                        "uncertain_operation_refs": list(
                            installation.uncertain_operation_refs
                        ),
                    }
                )
        return {
            "schema": "adaos.application.component_reference_index.v1",
            "components": {key: references[key] for key in sorted(references)},
        }

    def _release_components(self, release: ApplicationRelease) -> list[dict[str, Any]]:
        lifecycle_by_ref: dict[str, str] = {}
        composition = release.project_release.composition_lock
        if composition is not None:
            lifecycle_by_ref = {
                member.ref: member.lifecycle for member in composition.members
            }
        components = [
            {
                "component_ref": component.key,
                "package_digest": component.digest,
                "lifecycle": lifecycle_by_ref.get(component.key, "bound"),
            }
            for component in release.project_release.components
        ]
        by_ref = {item["component_ref"]: item for item in components}
        for dependency in release.project_release.resolved_dependencies:
            candidate = {
                "component_ref": dependency.key,
                "package_digest": dependency.package_digest,
                "lifecycle": "shared",
            }
            previous = by_ref.get(dependency.key)
            if previous is not None and previous != candidate:
                raise ApplicationServiceError(
                    "resolved dependency conflicts with an owned release component"
                )
            if previous is None:
                components.append(candidate)
                by_ref[dependency.key] = candidate
        return sorted(components, key=lambda item: item["component_ref"])

    @staticmethod
    def _release_shared_project_bindings(
        release: ApplicationRelease,
    ) -> tuple[dict[str, Any], ...]:
        composition = release.project_release.composition_lock
        if composition is None:
            return ()
        return tuple(
            {
                "provider_project_ref": item.project_ref,
                "project_release_digest": item.release_digest,
                "version_spec": item.version_spec,
            }
            for item in composition.project_dependencies
        )

    @staticmethod
    def _shared_component_materialization(
        components: list[dict[str, Any]],
        other_installations: Sequence[ApplicationInstallation],
        *,
        allow_reuse: bool,
    ) -> list[dict[str, Any]]:
        providers: dict[tuple[str, str], set[str]] = {}
        for installation in other_installations:
            for component in installation.component_refs:
                identity = (component["component_ref"], component["package_digest"])
                providers.setdefault(identity, set()).add(installation.application_id)
        result: list[dict[str, Any]] = []
        for component in components:
            identity = (component["component_ref"], component["package_digest"])
            provider_ids = sorted(providers.get(identity, ()))
            reusable = allow_reuse and component["lifecycle"] == "shared" and provider_ids
            result.append({
                **component,
                "materialization": "reuse" if reusable else "activate",
                "reused_from_application_ids": provider_ids,
            })
        return result

    def _release_package_refs(
        self, release: ApplicationRelease
    ) -> dict[str, Any]:
        """Resolve complete immutable package identities for lifecycle proof.

        Owned components carry full package references in ProjectRelease while
        resolved dependencies deliberately carry only compact lock data.  Read
        already materialized dependencies from the content-addressed store and
        ask the authenticated deployment release transport for missing target
        identities.  A mismatch remains fail-closed.
        """

        result = {item.key: item for item in release.project_release.components}
        dependencies = {
            item.key: item for item in release.project_release.resolved_dependencies
        }
        missing = [key for key in dependencies if key not in result]
        package_store = ContentAddressedPackageStore(
            self.store.state_dir / "artifact_pipeline" / "packages"
        )
        for key in tuple(missing):
            dependency = dependencies[key]
            try:
                _archive, verified = package_store.read_verified(
                    dependency.package_digest
                )
            except (FileNotFoundError, OSError, ValueError):
                continue
            package = verified.ref
            if (
                package.key != key
                or package.version != dependency.version
                or package.digest != dependency.package_digest
            ):
                raise ApplicationServiceError(
                    "resolved dependency package identity changed"
                )
            result[key] = package
            missing.remove(key)
        if missing:
            provider = getattr(self.executor, "release_packages", None)
            if callable(provider):
                supplied = provider(
                    release.project_release.project_id,
                    release.release_digest,
                )
                for package in supplied:
                    dependency = dependencies.get(package.key)
                    if dependency is None or package.key not in missing:
                        continue
                    if (
                        package.version != dependency.version
                        or package.digest != dependency.package_digest
                    ):
                        raise ApplicationServiceError(
                            "release transport dependency identity changed"
                        )
                    result[package.key] = package
                    missing.remove(package.key)
        return result

    @staticmethod
    def _component_conflicts(
        components: Sequence[Mapping[str, Any]],
        other_installations: Sequence[ApplicationInstallation],
        *,
        admitted_rebindings: tuple[Mapping[str, Any], ...] = (),
    ) -> list[dict[str, Any]]:
        target = {item["component_ref"]: item["package_digest"] for item in components}
        admitted = {
            (
                str(item.get("consumer_application_id") or ""),
                str(item.get("component_ref") or ""),
                str(item.get("from_package_digest") or ""),
                str(item.get("to_package_digest") or ""),
            )
            for item in admitted_rebindings
        }
        conflicts: list[dict[str, Any]] = []
        for installation in other_installations:
            for current in installation.component_refs:
                requested = target.get(current["component_ref"])
                if requested and requested != current["package_digest"]:
                    transition = (
                        installation.application_id,
                        current["component_ref"],
                        current["package_digest"],
                        requested,
                    )
                    if transition in admitted:
                        continue
                    conflicts.append(
                        {
                            "component_ref": current["component_ref"],
                            "requested_digest": requested,
                            "active_digest": current["package_digest"],
                            "active_application_id": installation.application_id,
                            "reason": "side_by_side_component_versions_not_supported",
                        }
                    )
        return sorted(
            conflicts,
            key=lambda item: (item["component_ref"], item["active_application_id"]),
        )

    def _shared_dependency_rebindings(
        self,
        application_id: str,
        release: ApplicationRelease,
        components: list[dict[str, Any]],
        other_installations: Sequence[ApplicationInstallation],
    ) -> tuple[dict[str, Any], ...]:
        """Find consumers that can follow a compatible provider release.

        This is deliberately narrower than matching a component name.  A
        consumer may follow either a shared Project dependency or a directly
        resolved shared component dependency.  In both cases its immutable
        version range must admit the provider's target version and its current
        local binding must still point at the provider's active package.
        """

        target_by_ref = {item["component_ref"]: item["package_digest"] for item in components}
        consumer_changes: list[tuple[ApplicationInstallation, tuple[Mapping[str, Any], ...]]] = []
        for installation in other_installations:
            changes = tuple(
                current for current in installation.component_refs
                if current["lifecycle"] == "shared"
                and current["component_ref"] in target_by_ref
                and current["package_digest"] != target_by_ref[current["component_ref"]]
            )
            if changes:
                consumer_changes.append((installation, changes))
        if not consumer_changes:
            return ()

        try:
            provider_installation = self.store.get_installation(application_id)
        except FileNotFoundError:
            return ()
        if provider_installation.status == "removed":
            return ()
        if provider_installation.installed_release_digest == release.release_digest:
            # Restoring this exact release cannot advance a provider release.
            # Do not resolve unrelated dependency archives or retarget other
            # Applications merely to review local runtime restoration.
            return ()
        try:
            provider_release = self.store.get_release(
                application_id, provider_installation.installed_release_digest
            )
        except FileNotFoundError:
            return ()
        current_project_digest = str(
            provider_release.project_release.release_digest or ""
        )
        target_project = release.project_release
        target_project_digest = str(target_project.release_digest or "")
        if not current_project_digest or not target_project_digest:
            return ()
        current_packages = self._release_package_refs(provider_release)
        target_packages = self._release_package_refs(release)
        provider_ref = f"project:{target_project.project_id}"
        result: list[dict[str, Any]] = []
        for installation, changes in consumer_changes:
            try:
                consumer_release = self.store.get_release(
                    installation.application_id,
                    installation.installed_release_digest,
                )
            except FileNotFoundError:
                continue
            composition = consumer_release.project_release.composition_lock
            immutable_lock = next(
                (
                    item
                    for item in (
                        composition.project_dependencies
                        if composition is not None
                        else ()
                    )
                    if item.project_ref == provider_ref
                ),
                None,
            )
            local_lock = next(
                (
                    item
                    for item in installation.shared_project_bindings
                    if item["provider_project_ref"] == provider_ref
                ),
                None,
            )
            observed_project_digest = str(
                (local_lock or {}).get("project_release_digest")
                or (immutable_lock.release_digest if immutable_lock else "")
            )
            version_spec = str(
                (local_lock or {}).get("version_spec")
                or (immutable_lock.version_spec if immutable_lock else "")
            )
            resolved = {
                item.key: item
                for item in consumer_release.project_release.resolved_dependencies
            }
            for current in changes:
                component_ref = str(current["component_ref"])
                requested = target_by_ref[component_ref]
                dependency = resolved.get(component_ref)
                current_package = current_packages.get(component_ref)
                target_package = target_packages.get(component_ref)
                project_compatible = False
                if (
                    immutable_lock is not None
                    and observed_project_digest == current_project_digest
                ):
                    try:
                        normalized = normalize_version_spec(version_spec)
                        project_compatible = not normalized or Version(
                            target_project.version
                        ) in SpecifierSet(normalized)
                    except Exception:
                        project_compatible = False
                if project_compatible and (
                    local_lock is not None
                    or (
                        dependency is not None
                        and dependency.package_digest == current["package_digest"]
                    )
                ):
                    result.append(
                        {
                            "consumer_application_id": installation.application_id,
                            "consumer_installation_id": installation.installation_id,
                            "expected_consumer_revision": installation.revision,
                            "component_ref": component_ref,
                            "from_package_digest": current["package_digest"],
                            "to_package_digest": requested,
                            "provider_project_ref": provider_ref,
                            "from_project_release_digest": current_project_digest,
                            "to_project_release_digest": target_project_digest,
                            "admitted_by_version_spec": version_spec,
                        }
                    )
                    continue

                # A component can be consumed directly without a Project-level
                # dependency (for example the desktop's shared voice runtime).
                # The provider relationship is proven by the active provider
                # package digest; the consumer's immutable dependency range is
                # the authority for advancing its local materialization.
                if (
                    immutable_lock is not None
                    or dependency is None
                    or current_package is None
                    or target_package is None
                    or current_package.digest != current["package_digest"]
                    or target_package.digest != requested
                ):
                    continue
                try:
                    direct_spec = normalize_version_spec(dependency.version_spec)
                    direct_compatible = not direct_spec or Version(
                        target_package.version
                    ) in SpecifierSet(direct_spec)
                except Exception:
                    direct_compatible = False
                if direct_compatible:
                    result.append(
                        {
                            "consumer_application_id": installation.application_id,
                            "consumer_installation_id": installation.installation_id,
                            "expected_consumer_revision": installation.revision,
                            "component_ref": component_ref,
                            "from_package_digest": current["package_digest"],
                            "to_package_digest": requested,
                            "binding_kind": "direct_component",
                            "from_component_version": current_package.version,
                            "to_component_version": target_package.version,
                            "admitted_by_version_spec": dependency.version_spec,
                        }
                    )
                    continue

                # Native CBS identity is independent of package topology and
                # package-version ranges.  When an exact direct dependency is
                # shared by another Application, admit a provider upgrade only
                # after recomputing exact contract + BindingDelivery equality
                # from verified immutable package bytes on this node.  The
                # target package may not have been materialized yet, so use the
                # deployment runtime's authenticated package transport without
                # changing activation authority.
                try:
                    ensure = getattr(self.executor, "ensure_verified_package", None)
                    if callable(ensure):
                        ensure(target_package)
                    package_store = ContentAddressedPackageStore(
                        self.store.state_dir / "artifact_pipeline" / "packages"
                    )
                    active_fingerprint = shared_skill_contract_fingerprint(
                        current_package, package_store
                    )
                    target_fingerprint = shared_skill_contract_fingerprint(
                        target_package, package_store
                    )
                except Exception:
                    continue
                if active_fingerprint != target_fingerprint:
                    continue
                evidence = {
                    "schema": "adaos.application.shared_cbs_rebinding_evidence.v1",
                    "component_ref": component_ref,
                    "from_package_digest": current["package_digest"],
                    "to_package_digest": requested,
                    "contract_fingerprint": active_fingerprint,
                    "admitted_by": (
                        "exact_capability_binding_and_entrypoint_equivalence"
                    ),
                }
                result.append(
                    {
                        "consumer_application_id": installation.application_id,
                        "consumer_installation_id": installation.installation_id,
                        "expected_consumer_revision": installation.revision,
                        "component_ref": component_ref,
                        "from_package_digest": current["package_digest"],
                        "to_package_digest": requested,
                        "binding_kind": "native_cbs_contract",
                        "from_component_version": current_package.version,
                        "to_component_version": target_package.version,
                        "admitted_by": evidence["admitted_by"],
                        "contract_fingerprint": active_fingerprint,
                        "evidence_digest": canonical_payload_digest(evidence),
                    }
                )
        return tuple(
            sorted(
                result,
                key=lambda item: (
                    item["consumer_application_id"],
                    item["component_ref"],
                ),
            )
        )

    def _prepare_shared_dependency_rebindings(
        self, raw_rebindings: Any
    ) -> tuple[tuple[ApplicationInstallation, ...], dict[str, int]]:
        rows = tuple(raw_rebindings or ())
        by_application: dict[str, list[Mapping[str, Any]]] = {}
        for raw in rows:
            if not isinstance(raw, Mapping):
                raise ApplicationServiceError(
                    "shared dependency rebinding plan is invalid"
                )
            application_id = str(raw.get("consumer_application_id") or "")
            by_application.setdefault(application_id, []).append(raw)
        updates: list[ApplicationInstallation] = []
        expected_revisions: dict[str, int] = {}
        for application_id, changes in sorted(by_application.items()):
            if not application_id:
                raise ApplicationServiceError(
                    "shared dependency rebinding consumer is required"
                )
            current = self.store.get_installation(application_id)
            expected = int(changes[0].get("expected_consumer_revision") or 0)
            if current.revision != expected or any(
                int(item.get("expected_consumer_revision") or 0) != expected
                for item in changes
            ):
                raise ApplicationServiceError(
                    "shared dependency consumer revision changed after review"
                )
            transitions = {
                str(item.get("component_ref") or ""): (
                    str(item.get("from_package_digest") or ""),
                    str(item.get("to_package_digest") or ""),
                )
                for item in changes
            }
            observed_refs: set[str] = set()
            component_refs: list[dict[str, Any]] = []
            for component in current.component_refs:
                component_ref = str(component["component_ref"])
                transition = transitions.get(component_ref)
                if transition is None:
                    component_refs.append(dict(component))
                    continue
                before, after = transition
                if (
                    component["lifecycle"] != "shared"
                    or component["package_digest"] != before
                    or not after
                ):
                    raise ApplicationServiceError(
                        "shared dependency binding changed after review"
                    )
                observed_refs.add(component_ref)
                component_refs.append(
                    {
                        **dict(component),
                        "package_digest": after,
                    }
                )
            if observed_refs != set(transitions):
                raise ApplicationServiceError(
                    "shared dependency binding is absent after review"
                )
            project_change = next(
                (
                    item
                    for item in changes
                    if str(item.get("provider_project_ref") or "")
                    and str(item.get("to_project_release_digest") or "")
                ),
                None,
            )
            project_bindings = current.shared_project_bindings
            if project_change is not None:
                project_bindings = tuple(
                    {
                        **dict(binding),
                        "project_release_digest": (
                            str(project_change["to_project_release_digest"])
                            if binding["provider_project_ref"]
                            == project_change["provider_project_ref"]
                            else binding["project_release_digest"]
                        ),
                    }
                    for binding in (
                        current.shared_project_bindings
                        or self._release_shared_project_bindings(
                            self.store.get_release(
                                current.application_id,
                                current.installed_release_digest,
                            )
                        )
                    )
                )
            updates.append(
                replace(
                    current,
                    component_refs=tuple(component_refs),
                    shared_project_bindings=project_bindings,
                    revision=current.revision + 1,
                    updated_at=utc_now(),
                )
            )
            expected_revisions[application_id] = current.revision
        return tuple(updates), expected_revisions

    @staticmethod
    def _compatibility_summary(release: ApplicationRelease) -> dict[str, Any]:
        composition = release.project_release.composition_lock
        compatibility = (
            dict(composition.compatibility) if composition is not None else {}
        )
        return {
            "platform": compatibility,
            "permissions": list(release.project_release.permissions),
            "migration": {
                "required": bool(release.project_release.migrations),
                "count": len(release.project_release.migrations),
                "rollback_mode": "snapshot_restore",
            },
            "contract_locks_present": release.project_release.contract_locks_present,
            "validation_evidence_count": len(
                release.project_release.validation_evidence
            ),
        }

    def _assigned_removed_roles(self, application_id: str, removed_roles: Iterable[str]) -> list[str]:
        removed = set(removed_roles)
        if not removed:
            return []
        grants = self.store.list_application_access_grants(application_id)
        return sorted({role for grant in grants for role in grant.application_roles if role in removed})

    def _permission_review(
        self,
        release: ApplicationRelease,
        *,
        previous_declarations: ReleaseAccessDeclarations | None = None,
    ) -> dict[str, Any]:
        profile = release.permission_profile
        items = [
            {**item.to_dict(), "requirement": requirement,
             "consent_stage": "on_use" if requirement == "optional" else "install_review"}
            for requirement, declarations in (
                ("required", profile.required),
                ("optional", profile.optional),
            )
            for item in declarations
        ]
        diff = None
        previous = None
        required_permissions = {item.permission_id for item in profile.required}
        approval_permissions = sorted(required_permissions)
        approval_required = bool(profile.flat_permissions)
        if previous_declarations is not None:
            previous = {
                "profile_digest": previous_declarations.permission_profile.digest,
                "role_model_digest": canonical_payload_digest(
                    [role.to_dict() for role in previous_declarations.application_roles]
                ),
            }
            diff = classify_access_profile_diff(
                previous_declarations.permission_profile,
                profile,
                old_roles=previous_declarations.application_roles,
                new_roles=release.application_roles,
            )
            roles = diff["role_changes"]
            roles["remap_required"] = self._assigned_removed_roles(release.application_id, roles["removed"])
            changes = diff["permission_changes"]
            approval_permissions = sorted(
                {
                    *changes.get("added", ()),
                    *changes.get("elevated", ()),
                } & required_permissions
            )
            approval_required = access_profile_update_requires_review(diff)
        return {
            "schema": "adaos.application.permission_review.v1",
            "profile_digest": profile.digest,
            "role_model_digest": release.role_model_digest,
            **({"previous": previous} if previous is not None else {}),
            "items": items,
            "required": [item.permission_id for item in profile.required],
            "optional": [item.permission_id for item in profile.optional],
            "approval_required": approval_required,
            "approval_permissions": approval_permissions,
            "diff": diff,
        }

    def plan_operation(
        self,
        application_id: str,
        kind: str,
        *,
        actor_ref: str,
        subnet_ref: str,
        capability: str,
        idempotency_key: str,
        expected_revision: int,
        release_digest: str | None = None,
        data_policy: str = "retain",
        update_track: str | None = None,
        update_policy: str = "auto_compatible",
        paused: bool = False,
        pinned_release_digest: str | None = None,
        access_redemption_id: str | None = None,
        component_ref: str | None = None,
        target_node_id: str | None = None,
        webspace_id: str = "desktop",
    ) -> ApplicationOperation:
        authority = _require_authority(
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability=capability,
            required_capability="applications.plan",
        )
        operation_kind = str(kind or "").strip().lower()
        if operation_kind not in {
            "install",
            "update",
            "remove",
            "select_track",
            "relocate_component",
            "install_component",
            "remove_component",
        }:
            raise ApplicationServiceError(
                "Core operation kind must be install, update, remove, select_track, "
                "relocate_component, install_component, or remove_component"
            )
        if data_policy not in {"retain", "delete", "snapshot_then_delete"}:
            raise ApplicationServiceError("data_policy is invalid")
        application = self.store.get_application(application_id)
        self._assert_management_preconditions(application, operation_kind)
        try:
            current_subscription = self.store.get_subscription(application_id)
        except FileNotFoundError:
            current_subscription = None
        deployment_snapshot: dict[str, Any] | None = None
        installation_revision: int | None = None
        if operation_kind == "select_track":
            current = None
            observed_revision = (
                current_subscription.revision if current_subscription is not None else 0
            )
        elif operation_kind in {
            "relocate_component",
            "install_component",
            "remove_component",
        }:
            try:
                current = self.store.get_installation(application_id)
            except FileNotFoundError:
                current = None
            if current is None or current.status != "active":
                raise ApplicationServiceError(
                    "Application must be installed before changing component placement"
                )
            installation_revision = current.revision
            snapshot_provider = getattr(self.executor, "deployment_snapshot", None)
            if not callable(snapshot_provider):
                raise ApplicationServiceError(
                    "Application placement planning is not configured"
                )
            raw_snapshot = snapshot_provider(application_id)
            if not isinstance(raw_snapshot, Mapping):
                raise ApplicationServiceError("Application deployment is missing")
            deployment_snapshot = dict(raw_snapshot)
            observed_revision = int(deployment_snapshot.get("revision") or 0)
        else:
            try:
                current = self.store.get_installation(application_id)
            except FileNotFoundError:
                current = None
            observed_revision = current.revision if current is not None else 0
        if observed_revision != expected_revision:
            from .store import ApplicationRevisionConflict

            raise ApplicationRevisionConflict(
                expected=expected_revision, observed=observed_revision
            )
        if (
            operation_kind == "install"
            and current is not None
            and current.status != "removed"
        ):
            raise ApplicationServiceError("Application is already installed")
        if operation_kind in {"update", "remove"} and (
            current is None or current.status == "removed"
        ):
            raise ApplicationServiceError(
                f"Application must be installed before {operation_kind}"
            )
        placement_change = None
        if operation_kind in {
            "relocate_component",
            "install_component",
            "remove_component",
        }:
            selected_component = str(component_ref or "").strip()
            if not selected_component:
                raise ApplicationServiceError("component_ref is required")
            placements = [
                dict(item)
                for item in (deployment_snapshot or {}).get("placements") or ()
                if isinstance(item, Mapping)
            ]
            current_placement = next(
                (
                    item
                    for item in placements
                    if str(item.get("component_ref") or "") == selected_component
                ),
                None,
            )
            if current_placement is None:
                raise ApplicationServiceError(
                    "component_ref is absent from the current Application deployment"
                )
            placement_disabled = str(current_placement.get("mode") or "") == "disabled"
            if operation_kind == "install_component" and not placement_disabled:
                raise ApplicationServiceError(
                    "component_ref is already installed in the Application deployment"
                )
            if operation_kind != "install_component" and placement_disabled:
                raise ApplicationServiceError(
                    "component_ref is already uninstalled from the Application deployment"
                )
            active_placements = [
                item for item in placements if str(item.get("mode") or "") != "disabled"
            ]
            if operation_kind == "remove_component" and len(active_placements) == 1:
                raise ApplicationServiceError(
                    "The final Application component requires full Application removal"
                )
            selected_target = str(target_node_id or "").strip()
            if (
                operation_kind in {"relocate_component", "install_component"}
                and not selected_target
            ):
                raise ApplicationServiceError(
                    "target_node_id is required for component placement"
                )
            component_descriptor = None
            if operation_kind == "install_component":
                release_digest_for_deployment = str(
                    (deployment_snapshot or {}).get("release_digest") or ""
                )
                release_for_deployment = self.store.get_release(
                    application_id,
                    release_digest_for_deployment,
                )
                component_descriptor = next(
                    (
                        item
                        for item in self._release_components(release_for_deployment)
                        if item["component_ref"] == selected_component
                    ),
                    None,
                )
                if component_descriptor is None:
                    raise ApplicationServiceError(
                        "component_ref is absent from the installed Application release"
                    )
            placement_change = {
                "component_ref": selected_component,
                "from": current_placement,
                "target_node_id": (
                    selected_target
                    if operation_kind in {"relocate_component", "install_component"}
                    else None
                ),
                "effect": (
                    "relocate"
                    if operation_kind == "relocate_component"
                    else "install"
                    if operation_kind == "install_component"
                    else "uninstall"
                ),
                "component": component_descriptor,
            }
        if operation_kind == "remove" and not bool(
            application.protection.get("active_installation_removable", True)
        ):
            raise ApplicationServiceError(
                "active protected system Application cannot remove itself; use a declared recovery surface"
            )
        release: ApplicationRelease | None = None
        components: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        shared_dependency_rebindings: tuple[dict[str, Any], ...] = ()
        compatibility: dict[str, Any] = {}
        previous_declarations: ReleaseAccessDeclarations | None = None
        if operation_kind in {"install", "update"}:
            if not release_digest:
                effective = self.effective_release(
                    application_id,
                    subscriber_subnet_ref=subnet_ref,
                )
                release_digest = str(effective.get("release_digest") or "")
            if not release_digest:
                raise ApplicationServiceError(
                    "no exact release is available for operation"
                )
            release = self.store.get_release(application_id, release_digest)
            channels = self.store.get_channels(application_id).get("channels") or {}
            public_release = application.visibility == "public" and (
                channels.get("stable") == release_digest
                or (
                    channels.get("stable") is not None
                    and channels.get("prerelease") == release_digest
                )
            )
            publisher_local = subnet_ref == application.publisher_ref
            access_receipt = None
            if not publisher_local and not public_release:
                if not access_redemption_id:
                    raise ApplicationServiceError(
                        "release installation requires a Trial access redemption"
                    )
                access_receipt = self.store.get_trial_redemption(access_redemption_id)
                if (
                    access_receipt.get("application_id") != application_id
                    or access_receipt.get("release_digest") != release_digest
                    or access_receipt.get("recipient_subnet_ref") != subnet_ref
                ):
                    raise ApplicationServiceError(
                        "Trial access redemption does not authorize this installation"
                    )
            components = self._release_components(release)
            other_installations = self._other_component_installations(application_id, components)
            components = self._shared_component_materialization(
                components, other_installations, allow_reuse=operation_kind == "install",
            )
            if operation_kind == "update":
                shared_dependency_rebindings = self._shared_dependency_rebindings(
                    application_id, release, components, other_installations,
                )
            conflicts = self._component_conflicts(
                components, other_installations,
                admitted_rebindings=shared_dependency_rebindings,
            )
            compatibility = self._compatibility_summary(release)
            if operation_kind == "update" and current is not None:
                previous_declarations = (ReleaseAccessDeclarations.from_release(release)
                    if current.installed_release_digest == release.release_digest
                    else self.store.get_release_access_declarations(application_id, current.installed_release_digest))
        removal = (
            self.simulate_removal(application_id, data_policy=data_policy)
            if operation_kind == "remove"
            else None
        )
        subscription_change = None
        if operation_kind == "select_track":
            subscription_change = ApplicationSubscription(
                application_id=application_id,
                update_track=str(update_track or "stable"),  # type: ignore[arg-type]
                update_policy=update_policy,  # type: ignore[arg-type]
                observed_release_digest=(
                    current_subscription.observed_release_digest
                    if current_subscription is not None
                    else None
                ),
                pinned_release_digest=pinned_release_digest,
                paused=paused,
                revision=expected_revision + 1,
            ).to_dict()
        subscription_default = None
        if (
            operation_kind == "install"
            and current_subscription is None
            and application.kind == "application"
        ):
            from adaos.services.operator_controls import application_update_policy_default

            subscription_default = {
                "update_track": "stable",
                "update_policy": application_update_policy_default(),
                "observed_release_digest": release_digest,
                "paused": False,
            }
        snapshot = {
            "required": operation_kind == "update",
            "mode": "snapshot_restore" if operation_kind == "update" else "none",
            "consistency_boundary": "artifact_activation_transaction"
            if operation_kind == "update"
            else None,
            "source_release_digest": current.installed_release_digest
            if current is not None and operation_kind == "update"
            else None,
            "retention": "until_successor_release_verified"
            if operation_kind == "update"
            else None,
        }
        runtime_target = None
        runtime_channel = (self.store.read_application_runtime_channel(application_id)
                           if operation_kind in {"install", "update", "remove"} else None)
        if operation_kind in {"install", "update"}:
            selected_webspace = str(webspace_id or "").strip()
            if not selected_webspace:
                raise ApplicationServiceError("webspace_id is required")
            current_runtime = runtime_channel.selected_edition
            preserve_edition = False
            if current_runtime is not None and current_runtime.source != "stable_installation":
                # Repairing the exact installed baseline may retain a
                # selected Beta. Installing/upgrading different Workspace
                # code cannot silently deselect its isolated data edition.
                preserve_edition = (operation_kind == "update" and current is not None
                                    and current.installed_release_digest == release_digest
                                    and data_policy == "retain")
                if not preserve_edition:
                    raise ApplicationServiceError(
                        "Select or restore Stable through the reviewed lifecycle before installing/updating Workspace code")
            runtime_target = {
                "kind": "preserve_edition" if preserve_edition else "edition" if current_runtime is not None else "placement",
                "webspace_id": None if current_runtime is not None else selected_webspace,
                "requested_webspace_id": selected_webspace,
                "source": "stable_installation",
                "release_digest": release_digest,
                "runtime_root_ref": "workspace",
                "expected_revision": (
                    current_runtime.revision if current_runtime is not None else 0
                ),
                "previous_source": (
                    current_runtime.source if current_runtime is not None else None
                ),
                "previous_release_digest": (
                    current_runtime.release_digest
                    if current_runtime is not None
                    else None
                ),
            }
        restores_baseline = (previous_declarations is not None and current is not None and release is not None
                             and current.installed_release_digest == release.release_digest)
        plan = {
            "schema": "adaos.application.operation_plan.v1",
            "application_id": application_id,
            "legacy_project_id": application.legacy_project_id,
            "application_kind": application.kind,
            "owner_application_id": application.owner_application_id,
            "actor_ref": actor_ref,
            "subnet_ref": subnet_ref,
            "authority": authority,
            "idempotency_key": idempotency_key,
            "kind": operation_kind,
            "expected_revision": expected_revision,
            "release_digest": release_digest,
            "review_summary": (
                f"Restore the installed release of Application {application_id}; its version will not change."
                if restores_baseline
                else f"Review {operation_kind} for Application {application_id}."
            ),
            "purpose": "restore_runtime" if restores_baseline else operation_kind,
            "can_apply": not conflicts,
            "source_version": previous_declarations.version if previous_declarations is not None else None,
            "target_version": release.project_release.version if release is not None else None,
            "required_apply_capability": "applications.apply",
            "permissions": (
                list(release.project_release.permissions) if release is not None else []
            ),
            "permission_review": (
                self._permission_review(
                    release,
                    previous_declarations=previous_declarations,
                )
                if release is not None
                else None
            ),
            "components": components,
            "conflicts": conflicts,
            "shared_dependency_rebindings": [
                dict(item) for item in shared_dependency_rebindings
            ],
            "compatibility": compatibility,
            "snapshot": snapshot,
            "removal": removal,
            "data_policy": data_policy,
            "subscription_change": subscription_change,
            "subscription_default": subscription_default,
            "runtime_target": runtime_target,
            **({"expected_channel": runtime_channel.review_payload()} if runtime_channel is not None else {}),
            "expected_runtime_selections": [s.to_dict() for s in sorted(runtime_channel.placements,
                key=lambda item: item.webspace_id)] if operation_kind == "remove" else None,
            "placement_change": placement_change,
            "installation_revision": installation_revision,
            "access": {
                "mode": (
                    "publisher_local"
                    if publisher_local
                    else "public_channel"
                    if public_release
                    else "trial_redemption"
                ),
                "redemption_id": access_redemption_id,
            }
            if operation_kind in {"install", "update"}
            else None,
        }
        plan_digest = canonical_payload_digest(plan)
        identity = hashlib.sha256(
            f"{plan_digest}:{idempotency_key}".encode("utf-8")
        ).hexdigest()[:32]
        operation = ApplicationOperation(
            operation_id=f"appop.{identity}",
            application_id=application_id,
            kind=operation_kind,
            status="planned",
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            plan_digest=plan_digest,
            idempotency_key=idempotency_key,
            expected_revision=expected_revision,
            revision=1,
            plan=plan,
        )
        stored = self.store.put_operation(operation)
        self._publish_operation(stored)
        return stored

    def _transition_operation(
        self,
        operation: ApplicationOperation,
        status: str,
        *,
        result: Mapping[str, Any] | None = None,
        recovery_reason: str | None = None,
    ) -> ApplicationOperation:
        updated = replace(
            operation,
            status=status,
            result=dict(result or operation.result),
            recovery_reason=recovery_reason,
            revision=operation.revision + 1,
            updated_at=utc_now(),
        )
        saved = self.store.save_operation(updated, expected_revision=operation.revision)
        self._publish_operation(saved)
        return saved

    def _executor_materialized_exact_installation(
        self,
        operation: ApplicationOperation,
        installation: ApplicationInstallation | None,
        *,
        snapshot_ref: str | None,
    ) -> bool:
        """Recognize the exact installation committed by the deployment executor.

        The project deployment executor owns the atomic workspace activation and
        may reconcile the ApplicationInstallation before returning.  That is not
        a concurrent writer when the resulting revision and complete reviewed
        closure are exactly the ones this operation requested.
        """
        if operation.kind not in {"install", "update"} or installation is None:
            return False
        if operation.plan.get("shared_dependency_rebindings"):
            # Rebinding other installations is committed by this service as one
            # compare-and-swap batch and cannot be inferred from the provider's
            # installation alone.
            return False
        if installation.revision != operation.expected_revision + 1:
            return False
        if installation.status != "active":
            return False
        if installation.installed_release_digest != str(
            operation.plan.get("release_digest") or ""
        ):
            return False

        def component_identity(raw: Mapping[str, Any]) -> tuple[str, str, str]:
            return (
                str(raw.get("component_ref") or ""),
                str(raw.get("package_digest") or ""),
                str(raw.get("lifecycle") or ""),
            )

        reviewed_components = tuple(
            sorted(
                (
                    component_identity(item)
                    for item in operation.plan.get("components") or ()
                    if isinstance(item, Mapping)
                ),
                key=lambda item: item[0],
            )
        )
        materialized_components = tuple(
            component_identity(item) for item in installation.component_refs
        )
        if materialized_components != reviewed_components:
            return False
        release = self.store.get_release(
            operation.application_id,
            str(operation.plan.get("release_digest") or ""),
        )
        if (
            installation.shared_project_bindings
            != self._release_shared_project_bindings(release)
        ):
            return False
        if installation.data_policy != str(
            operation.plan.get("data_policy") or "retain"
        ):
            return False
        return installation.snapshot_ref == snapshot_ref

    def apply_operation(
        self,
        operation_id: str,
        *,
        plan_digest: str,
        idempotency_key: str,
        actor_ref: str,
        subnet_ref: str,
        capability: str,
    ) -> ApplicationOperation:
        """Serialize authority changes for one Application aggregate.

        Registry auto-update, an operator-reviewed batch, and recovery can all
        observe the same revision.  Only one may execute its expensive runtime
        transition; followers revalidate after the winner releases the lease.
        """

        operation = self.store.get_operation(operation_id)
        if operation.plan.get("schema") == "adaos.application.lifecycle_plan.v1":
            raise ApplicationServiceError("Use the Core lifecycle apply boundary for this reviewed operation")
        token = hashlib.sha256(operation.application_id.encode("utf-8")).hexdigest()
        lease = self.store.root / "operation-leases" / f"{token}.lock"
        with mutation_lock(lease, timeout_s=_OPERATION_LEASE_TIMEOUT):
            return self._apply_operation_locked(
                operation_id,
                plan_digest=plan_digest,
                idempotency_key=idempotency_key,
                actor_ref=actor_ref,
                subnet_ref=subnet_ref,
                capability=capability,
            )

    def _apply_operation_locked(
        self,
        operation_id: str,
        *,
        plan_digest: str,
        idempotency_key: str,
        actor_ref: str,
        subnet_ref: str,
        capability: str,
    ) -> ApplicationOperation:
        operation = self.store.get_operation(operation_id)
        _require_authority(
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            capability=capability,
            required_capability="applications.apply",
        )
        if operation.actor_ref != actor_ref or operation.subnet_ref != subnet_ref:
            raise ApplicationServiceError(
                "operation authority does not match reviewed plan"
            )
        # Older Applications releases projected ``operation_id`` as the
        # reviewed idempotency identity.  The operation id is derived from the
        # exact plan digest and original idempotency key, and authority was
        # checked above, so accepting that stable operation identity is just
        # as fail-closed as accepting the original key.  New consumers should
        # send ``operation.idempotency_key`` directly.
        idempotency_identity_matches = idempotency_key in {
            operation.idempotency_key,
            operation.operation_id,
        }
        if operation.plan_digest != plan_digest or not idempotency_identity_matches:
            raise ApplicationServiceError(
                "reviewed plan or idempotency identity does not match"
            )
        if operation.status == "succeeded":
            return operation
        if operation.status != "planned":
            raise ApplicationServiceError(
                f"operation cannot apply from {operation.status}"
            )
        conflicts = list(operation.plan.get("conflicts") or [])
        if conflicts:
            raise ApplicationPlanConflict(conflicts)

        with self.component_effect_lease(operation):
            return self._apply_reviewed_operation(operation)

    @contextmanager
    def component_effect_lease(self, operation: ApplicationOperation, *,
                               timeout_s: float = _OPERATION_LEASE_TIMEOUT) -> Iterator[None]:
        """Keep the shared component review current through one local effect."""
        refs = {item["component_ref"] for item in operation.plan.get("components") or ()}
        placement = operation.plan.get("placement_change") or {}
        if placement.get("component_ref"):
            refs.add(placement["component_ref"])
        if operation.kind in {"update", "remove"}:
            try:
                previous = self.store.get_installation(operation.application_id)
            except FileNotFoundError:
                pass  # the operation's revision check will report the missing installation
            else:
                refs.update(item["component_ref"] for item in previous.component_refs)

        deadline = monotonic() + timeout_s
        with ExitStack() as locks:
            for ref in sorted(refs):
                identity = hashlib.sha256(ref.encode("utf-8")).hexdigest()
                lease = self.store.root / "operation-leases" / f"component-{identity}.lock"
                locks.enter_context(mutation_lock(lease, timeout_s=max(0.0, deadline - monotonic())))
            yield

    def _reject_review_change(self, operation: ApplicationOperation, reason: str,
                              **details: Any) -> ApplicationOperation:
        return self._transition_operation(operation, "failed", recovery_reason=reason,
            result={"ok": False, "status": "blocked", "error": reason, "effects_started": False, **details})

    def _removal_review_blockers(self, operation: ApplicationOperation) -> list[dict[str, Any]]:
        removal = operation.plan.get("removal") or {}
        reviewed = {item["component_ref"]: item.get("remove_package", True) for item in removal.get("components") or ()}
        current = self.simulate_removal(operation.application_id)
        return [item for item in current["components"]
                if reviewed.get(item["component_ref"], True) and not item["remove_package"]]

    def _recheck_component_review(self, operation: ApplicationOperation) -> ApplicationOperation | None:
        if operation.kind == "remove":
            retained = self._removal_review_blockers(operation)
            if retained:
                return self._reject_review_change(operation, "component_removal_review_changed", components=retained)
            return None
        if operation.kind not in {"install", "update"}:
            return None

        components = list(operation.plan.get("components") or ())
        other_installations = self._other_component_installations(operation.application_id, components)
        rebindings = tuple(operation.plan.get("shared_dependency_rebindings") or ())
        conflicts = self._component_conflicts(components, other_installations, admitted_rebindings=rebindings)
        if conflicts:
            return self._reject_review_change(operation, "component_conflicts_review_changed", conflicts=conflicts)

        reused = [item for item in components if item.get("materialization") == "reuse"]
        if reused:
            current = self._shared_component_materialization(reused, other_installations, allow_reuse=True)
            unavailable = [item for item in current if item["materialization"] != "reuse"]
            if unavailable:
                return self._reject_review_change(operation, "component_reuse_review_changed", components=unavailable)
        if rebindings:
            try:
                self._prepare_shared_dependency_rebindings(rebindings)
            except (ApplicationServiceError, FileNotFoundError, ValueError):
                return self._reject_review_change(operation, "shared_dependency_rebinding_review_changed",
                    consumer_application_ids=sorted({item["consumer_application_id"] for item in rebindings}))
        return None

    @staticmethod
    def _access_declarations_match_review(release: ApplicationRelease, review: Mapping[str, Any]) -> bool:
        profile_digest = review.get("profile_digest")
        role_digest = review.get("role_model_digest")
        if profile_digest is not None and role_digest is not None:
            return (profile_digest, role_digest) == (release.permission_profile_digest, release.role_model_digest)

        # Older plans omit one or both declaration digests. The exact
        # ProjectRelease supplies the declarations it bound at review time.
        project = release.project_release
        composition = project.composition_lock
        if profile_digest is None:
            profile = ApplicationPermissionProfile.from_mapping(
                composition.permission_profile if composition else None, legacy_permissions=project.permissions,
            )
            profile_digest = profile.digest
        if role_digest is None:
            roles = normalize_application_roles(composition.application_roles if composition else (),
                                                known_permissions=project.permissions)
            role_digest = canonical_payload_digest([role.to_dict() for role in roles])
        return (profile_digest, role_digest) == (release.permission_profile_digest, release.role_model_digest)

    def _apply_reviewed_operation(self, operation: ApplicationOperation) -> ApplicationOperation:
        if operation.kind in {"install", "update", "remove"}:
            try:
                current_installation = self.store.get_installation(
                    operation.application_id
                )
            except FileNotFoundError:
                current_installation = None
            current_revision = (
                current_installation.revision
                if current_installation is not None
                else 0
            )
            if current_revision != operation.expected_revision:
                from .store import ApplicationRevisionConflict

                raise ApplicationRevisionConflict(
                    expected=operation.expected_revision,
                    observed=current_revision,
                )
        application = self.store.get_application(operation.application_id)
        self._assert_management_preconditions(application, operation.kind)
        if operation.kind in {"install", "update", "remove"}:
            observed = self.store.read_application_runtime_channel(operation.application_id)
            review = operation.plan.get("expected_channel")
            if review is not None:
                matches = observed.review_payload() == review
            elif operation.kind == "remove":
                expected = tuple(RuntimeSelection.from_mapping(item)
                                 for item in operation.plan.get("expected_runtime_selections") or ())
                matches = observed.matches_review(expected, None)
            else:
                # Old unstarted operation plans cannot identify an unplaced
                # edition or prove an empty post-retirement cut.
                target = operation.plan.get("runtime_target") or {}
                placement = observed.placement(str(target.get("webspace_id") or ""))
                matches = (bool(observed.placements) or not (observed.edition_revision or observed.placements_revision))
                matches = matches and (observed.selected_edition is None
                                       or observed.selected_edition.source == "stable_installation")
                matches = matches and (
                    (placement.revision if placement else 0) == target.get("expected_revision")
                    and (placement.source if placement else None) == target.get("previous_source")
                    and (placement.release_digest if placement else None) == target.get("previous_release_digest"))
            if not matches:
                if operation.kind == "remove":
                    raise ApplicationServiceError("Selected Application runtime changed; review a new uninstall plan")
                return self._reject_review_change(operation, "runtime_channel_review_changed")
        if operation.kind == "select_track":
            raw_subscription = operation.plan.get("subscription_change")
            if not isinstance(raw_subscription, Mapping):
                raise ApplicationServiceError(
                    "select_track plan is missing subscription state"
                )
            subscription = ApplicationSubscription.from_mapping(raw_subscription)
            self.store.save_subscription(
                subscription, expected_revision=operation.expected_revision
            )
            return self._transition_operation(
                operation,
                "succeeded",
                result={"subscription": subscription.to_dict()},
            )
        if self.executor is None:
            raise ApplicationServiceError(
                "Application operation executor is not configured"
            )
        changed_review = self._recheck_component_review(operation)
        if changed_review is not None:
            return changed_review
        if operation.kind == "remove":
            from .aggregate_removal import apply_reviewed_removal
            return apply_reviewed_removal(self, operation)
        install_access = None
        if operation.kind in {"install", "update"}:
            review = operation.plan.get("permission_review")
            permission_review = review if isinstance(review, Mapping) else {}
            target_digest = str(operation.plan.get("release_digest") or "")
            try:
                release = self.store.get_release(operation.application_id, target_digest)
                declarations_match = self._access_declarations_match_review(release, permission_review)
                if declarations_match and operation.kind == "update" and current_installation is not None:
                    baseline_digest = current_installation.installed_release_digest
                    baseline = (release if baseline_digest == target_digest
                                else self.store.get_release(operation.application_id, baseline_digest))
                    declarations_match = self._access_declarations_match_review(
                        baseline, permission_review.get("previous") or {},
                    )
            except (OSError, ValueError, ApplicationStoreError):
                return self._reject_review_change(operation, "application_release_access_unavailable")
            if not declarations_match:
                return self._reject_review_change(operation, "application_permission_review_changed")
            if operation.kind == "update":
                roles = (permission_review.get("diff") or {}).get("role_changes") or {}
                remap = set(self._assigned_removed_roles(operation.application_id, roles.get("removed") or ()))
                if (remap.difference(roles.get("remap_required") or ())
                        or ((remap or roles.get("elevated")) and not permission_review.get("approval_required"))):
                    return self._reject_review_change(operation, "application_role_review_changed")
            install_access = self._ensure_install_access(
                release,
                subnet_ref=operation.subnet_ref,
                issuer_ref=operation.actor_ref,
                reviewed_permissions=tuple(permission_review.get("approval_permissions") or ()),
            )
        applying = self._transition_operation(operation, "applying")
        try:
            result = dict(self.executor(operation.plan))
        except Exception as exc:
            self._transition_operation(
                applying,
                "unknown",
                recovery_reason=f"executor_outcome_unknown:{type(exc).__name__}:{exc}",
            )
            raise
        from .execution_outcome import rejected_before_activation
        if rejected_before_activation(result):
            return self._transition_operation(
                applying, "failed", result=result,
                recovery_reason=str(result["reason"]),
            )
        snapshot_ref = None
        snapshot_plan = operation.plan.get("snapshot")
        if isinstance(snapshot_plan, Mapping) and bool(snapshot_plan.get("required")):
            receipt = result.get("snapshot_receipt")
            expected_source = str(snapshot_plan.get("source_release_digest") or "")
            if (
                not isinstance(receipt, Mapping)
                or not str(receipt.get("snapshot_ref") or "").strip()
                or str(receipt.get("source_release_digest") or "") != expected_source
                or str(receipt.get("consistency_boundary") or "")
                != str(snapshot_plan.get("consistency_boundary") or "")
            ):
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="required_snapshot_receipt_invalid",
                )
            snapshot_ref = str(receipt["snapshot_ref"])
            self.store.put_snapshot_receipt(snapshot_ref, receipt)
        if not bool(result.get("ok")) or str(result.get("status") or "") not in {
            "succeeded",
            "active",
            "removed",
        }:
            if snapshot_ref is not None:
                restore = result.get("restore_receipt")
                if (
                    not isinstance(restore, Mapping)
                    or str(restore.get("snapshot_ref") or "") != snapshot_ref
                    or str(restore.get("restored_release_digest") or "")
                    != str((snapshot_plan or {}).get("source_release_digest") or "")
                    or str(restore.get("status") or "") != "restored"
                ):
                    return self._transition_operation(
                        applying,
                        "unknown",
                        result=result,
                        recovery_reason="snapshot_restore_outcome_unknown",
                    )
                self.store.put_snapshot_receipt(
                    f"restore:{snapshot_ref}",
                    restore,
                )
            return self._transition_operation(
                applying,
                "failed",
                result=result,
                recovery_reason=str(result.get("reason") or "executor_rejected"),
            )
        if operation.kind == "install_component":
            try:
                current_installation = self.store.get_installation(
                    operation.application_id
                )
            except FileNotFoundError:
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="installation_missing_after_component_install",
                )
            reviewed_installation_revision = int(
                operation.plan.get("installation_revision") or 0
            )
            if current_installation.revision != reviewed_installation_revision:
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="installation_revision_changed_after_component_install",
                )
            change = operation.plan.get("placement_change")
            component = change.get("component") if isinstance(change, Mapping) else None
            component_ref = (
                str(component.get("component_ref") or "").strip()
                if isinstance(component, Mapping)
                else ""
            )
            if not component_ref or any(
                str(item.get("component_ref") or "") == component_ref
                for item in current_installation.component_refs
            ):
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="installed_component_invalid_or_already_present",
                )
            installation = replace(
                current_installation,
                component_refs=(*current_installation.component_refs, dict(component)),
                revision=current_installation.revision + 1,
                updated_at=utc_now(),
            )
            self.store.save_installation(
                installation,
                expected_revision=current_installation.revision,
            )
            return self._transition_operation(
                applying,
                "succeeded",
                result={**result, "installation": installation.to_dict()},
            )
        if operation.kind == "relocate_component":
            return self._transition_operation(
                applying,
                "succeeded",
                result=result,
            )
        if operation.kind == "remove_component":
            try:
                current_installation = self.store.get_installation(
                    operation.application_id
                )
            except FileNotFoundError:
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="installation_missing_after_component_removal",
                )
            reviewed_installation_revision = int(
                operation.plan.get("installation_revision") or 0
            )
            if current_installation.revision != reviewed_installation_revision:
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="installation_revision_changed_after_component_removal",
                )
            change = operation.plan.get("placement_change")
            component_ref = (
                str(change.get("component_ref") or "").strip()
                if isinstance(change, Mapping)
                else ""
            )
            remaining_components = tuple(
                item
                for item in current_installation.component_refs
                if str(item.get("component_ref") or "") != component_ref
            )
            if not component_ref or len(remaining_components) >= len(
                current_installation.component_refs
            ):
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="removed_component_absent_from_installation",
                )
            installation = replace(
                current_installation,
                component_refs=remaining_components,
                revision=current_installation.revision + 1,
                updated_at=utc_now(),
            )
            self.store.save_installation(
                installation,
                expected_revision=current_installation.revision,
            )
            return self._transition_operation(
                applying,
                "succeeded",
                result={**result, "installation": installation.to_dict()},
            )
        current: ApplicationInstallation | None
        try:
            current = self.store.get_installation(operation.application_id)
        except FileNotFoundError:
            current = None
        observed_revision = current.revision if current is not None else 0
        executor_materialized_installation = False
        if observed_revision != operation.expected_revision:
            executor_materialized_installation = (
                self._executor_materialized_exact_installation(
                    operation,
                    current,
                    snapshot_ref=snapshot_ref,
                )
            )
            if not executor_materialized_installation:
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason="installation_revision_changed_after_execution",
                )
        if operation.kind not in {"install", "update"}:
            raise ApplicationServiceError("Unexpected operation after aggregate effect dispatch")
        if executor_materialized_installation:
            assert current is not None
            installation = current
        else:
            installation = ApplicationInstallation(
                installation_id=current.installation_id
                if current
                else f"installation:{operation.application_id}",
                application_id=operation.application_id,
                installed_release_digest=str(operation.plan["release_digest"]),
                component_refs=tuple(operation.plan.get("components") or ()),
                shared_project_bindings=self._release_shared_project_bindings(
                    self.store.get_release(
                        operation.application_id,
                        str(operation.plan["release_digest"]),
                    )
                ),
                data_policy=str(operation.plan.get("data_policy") or "retain"),
                status="active",
                revision=observed_revision + 1,
                legacy_deployment_id=current.legacy_deployment_id
                if current
                else None,
                snapshot_ref=snapshot_ref,
                created_at=current.created_at if current else utc_now(),
                updated_at=utc_now(),
            )
        shared_rebindings: tuple[ApplicationInstallation, ...] = ()
        shared_expected_revisions: dict[str, int] = {}
        if operation.kind == "update":
            try:
                (
                    shared_rebindings,
                    shared_expected_revisions,
                ) = self._prepare_shared_dependency_rebindings(
                    operation.plan.get("shared_dependency_rebindings")
                )
            except Exception as exc:
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=result,
                    recovery_reason=(
                        "shared_dependency_rebinding_changed_after_execution:"
                        f"{type(exc).__name__}:{exc}"
                    ),
                )
        if executor_materialized_installation:
            pass
        elif shared_rebindings:
            expected_revisions = {
                operation.application_id: observed_revision,
                **shared_expected_revisions,
            }
            self.store.save_installations_batch(
                (installation, *shared_rebindings),
                expected_revisions=expected_revisions,
            )
        else:
            self.store.save_installation(
                installation, expected_revision=observed_revision
            )
        subscription_result = None
        raw_subscription_default = operation.plan.get("subscription_default")
        if operation.kind == "install" and isinstance(
            raw_subscription_default, Mapping
        ):
            try:
                subscription_result = self.store.get_subscription(
                    operation.application_id
                )
            except FileNotFoundError:
                subscription_result = self.store.save_subscription(
                    ApplicationSubscription(
                        application_id=operation.application_id,
                        update_track=str(
                            raw_subscription_default.get("update_track") or "stable"
                        ),  # type: ignore[arg-type]
                        update_policy=str(
                            raw_subscription_default.get("update_policy")
                            or "auto_compatible"
                        ),  # type: ignore[arg-type]
                        observed_release_digest=str(
                            raw_subscription_default.get("observed_release_digest")
                            or ""
                        )
                        or None,
                        paused=bool(raw_subscription_default.get("paused", False)),
                        revision=1,
                    ),
                    expected_revision=0,
                )
        operation_result = {**result, "installation": installation.to_dict()}
        if shared_rebindings:
            operation_result["shared_dependency_rebindings"] = [
                item.to_dict() for item in shared_rebindings
            ]
        if install_access is not None:
            operation_result["install_access"] = install_access
        if subscription_result is not None:
            operation_result["subscription"] = subscription_result.to_dict()
        if operation.kind in {"install", "update"}:
            raw_runtime_target = operation.plan.get("runtime_target")
            if not isinstance(raw_runtime_target, Mapping):
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=operation_result,
                    recovery_reason="native_cbs_runtime_target_missing",
                )
            try:
                native_activation = self._activate_native_runtime(
                    application_id=operation.application_id,
                    release_digest=str(operation.plan.get("release_digest") or ""),
                    admission=(
                        result.get("cbs_admission")
                        if isinstance(result.get("cbs_admission"), Mapping)
                        else None
                    ),
                    runtime_target=raw_runtime_target,
                    actor_ref=operation.actor_ref,
                    subnet_ref=operation.subnet_ref,
                    workspace_activation=(result.get("workspace_activation")
                        if isinstance(result.get("workspace_activation"), Mapping) else None),
                    expected_channel=operation.plan.get("expected_channel"),
                )
            except Exception as exc:
                return self._transition_operation(
                    applying,
                    "unknown",
                    result=operation_result,
                    recovery_reason=(
                        "native_cbs_runtime_activation_failed:"
                        f"{type(exc).__name__}:{exc}"
                    ),
                )
            operation_result["native_cbs_activation"] = native_activation
        return self._transition_operation(
            applying,
            "succeeded",
            result=operation_result,
        )

    def reconcile_operation(
        self,
        operation_id: str,
        *,
        observer: Callable[[ApplicationOperation], Mapping[str, Any]],
    ) -> ApplicationOperation:
        operation = self.store.get_operation(operation_id)
        if operation.status not in {"unknown", "applying", "reconciling"}:
            return operation
        reconciling = (
            operation
            if operation.status == "reconciling"
            else self._transition_operation(operation, "reconciling")
        )
        from .execution_outcome import rejected_before_activation
        if (operation.recovery_reason == "required_snapshot_receipt_invalid"
                and rejected_before_activation(operation.result or {})):
            return self._transition_operation(
                reconciling, "failed", result=operation.result,
                recovery_reason=str(operation.result["reason"]),
            )
        observed = dict(observer(reconciling))
        status = str(observed.get("status") or "unknown")
        if status not in {"succeeded", "failed", "unknown"}:
            status = "unknown"
        return self._transition_operation(
            reconciling,
            status,
            result=observed,
            recovery_reason=None
            if status != "unknown"
            else str(observed.get("reason") or "authoritative_state_inconclusive"),
        )

    def simulate_removal(
        self, application_id: str, *, data_policy: str = "retain"
    ) -> dict[str, Any]:
        installation = self.store.get_installation(application_id)
        index = self.component_references(
            component_refs=(item["component_ref"] for item in installation.component_refs),
        )["components"]
        components: list[dict[str, Any]] = []
        for component in installation.component_refs:
            others = [
                item
                for item in index.get(component["component_ref"], [])
                if item["application_id"] != application_id
            ]
            holds = [
                hold
                for item in index.get(component["component_ref"], [])
                for field_name in (
                    "active_runtime_leases",
                    "rollback_holds",
                    "uncertain_operation_refs",
                )
                for hold in item.get(field_name, [])
            ]
            components.append(
                {
                    "component_ref": component["component_ref"],
                    "package_digest": component["package_digest"],
                    "remove_package": not others and not holds,
                    "retained_by_applications": sorted(
                        {item["application_id"] for item in others}
                    ),
                    "retained_by_holds": sorted(set(holds)),
                }
            )
        return {
            "application_id": application_id,
            "installation_revision": installation.revision,
            "components": components,
            "data_outcome": data_policy,
        }

    def _runtime_admission(self, application_id, selected, installation, *, transition_pending=None, channels=None):
        from .lifecycle import observe_effective_runtime_admission

        try:
            return observe_effective_runtime_admission(
                self.store.state_dir, application_id, selected, installation, store=self.store,
                transition_pending=transition_pending, workspace_channels=channels,
            )
        except (OSError, ValueError, RuntimeError):
            return {"admission": "unavailable", "reason": "InvalidAdmissionMetadata",
                    "expires_at": None, "remaining_seconds": None}

    def _read_model(
        self,
        application: Application,
        *,
        installation: ApplicationInstallation | None,
        subscription: ApplicationSubscription | None,
        runtime_channel: RuntimeChannelSnapshot,
        operation: ApplicationOperation | None,
        subscriber_subnet_ref: str | None,
        transition_pending: bool | None = None,
        channels: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if channels is None:
            channels = self.store.get_channels(application.application_id).get("channels") or {}
        channels = dict(channels)
        runtime_selections = tuple(sorted(runtime_channel.placements, key=lambda item: item.webspace_id))
        edition = runtime_channel.selected_edition
        local_beta = bool(edition and edition.source == "local_trial")
        local_beta_digests = {edition.release_digest} if local_beta else set()
        effective_installed = installation is not None or local_beta
        prerelease_following = bool(
            subscription and subscription.update_track == "prerelease"
        )
        effective = self._effective_release_from_state(
            application.application_id,
            channels=channels,
            subscription=subscription,
            subscriber_subnet_ref=subscriber_subnet_ref,
            include_release=False,
        )
        releases: dict[str, ApplicationRelease] = {}

        def read_release(digest: str) -> ApplicationRelease:
            if digest not in releases:
                releases[digest] = self.store.get_release(application.application_id, digest)
            return releases[digest]

        if effective_digest := effective.get("release_digest"):
            effective["release"] = read_release(effective_digest).to_dict()
        update_offer = self._update_offer(application.application_id, channels=channels,
            subscription=subscription, installation=installation, subscriber_subnet_ref=subscriber_subnet_ref, effective=effective)
        update_available = update_offer["available"]

        def release_for(digest: str | None) -> dict[str, Any] | None:
            if not digest:
                return None
            try:
                return read_release(digest).to_dict()
            except FileNotFoundError:
                return None

        installed_release = release_for(
            installation.installed_release_digest if installation else None
        )
        local_beta_releases = [
            release
            for digest in sorted(local_beta_digests)
            if (release := release_for(digest)) is not None
        ]
        local_beta_release = (
            local_beta_releases[0] if len(local_beta_releases) == 1 else None
        )
        active_release = (local_beta_release if local_beta else
                          installed_release if edition is None or (
                              installation is not None and installation.installed_release_digest == edition.release_digest)
                          else release_for(edition.release_digest))

        return {
            "application": application.to_dict(),
            # An active local Trial is the selected logical edition, even
            # if no Workspace currently presents it and no Stable is installed.
            "installed": effective_installed,
            "installation": installation.to_dict() if installation else None,
            "available": bool(channels.get("stable"))
            or application.visibility != "public",
            "update_available": update_available,
            "update_offer": update_offer,
            "pinned": bool(subscription and subscription.update_policy == "pinned"),
            "prerelease_following": prerelease_following,
            "use_prerelease": local_beta or prerelease_following,
            "local_beta_active": local_beta,
            "runtime_admission": self._runtime_admission(application.application_id, edition, installation,
                                                        transition_pending=transition_pending, channels=channels),
            "runtime_selections": [item.to_dict() for item in runtime_selections],
            "selected_edition": edition.to_dict() if edition else None,
            "edition_revision": runtime_channel.edition_revision,
            "placements_revision": runtime_channel.placements_revision,
            "auto_update_enabled": bool(
                subscription.update_policy == "auto_compatible"
                if subscription is not None
                else installation is not None
            ),
            "retired": application.lifecycle in {"retired", "archived"},
            "subscription": subscription.to_dict() if subscription else None,
            "channels": channels,
            # Stable installation and selected Trial are separate lifecycle
            # facts.  Consumers that render the effective runtime should use
            # active_release while migration/rollback logic keeps using
            # installed_release as its stable baseline.
            "installed_release": installed_release,
            "local_beta_release": local_beta_release,
            "local_beta_releases": local_beta_releases,
            "active_release": active_release,
            "marketplace_release": release_for(channels.get("stable")),
            "prerelease_release": release_for(channels.get("prerelease")),
            "effective_release": effective,
            "operation": operation.to_dict() if operation else None,
        }

    def _read_summary_model(
        self,
        application: Application,
        *,
        installation: ApplicationInstallation | None,
        subscription: ApplicationSubscription | None,
        runtime_channel: RuntimeChannelSnapshot,
        operation: Mapping[str, Any] | None,
        subscriber_subnet_ref: str | None,
        channels: Mapping[str, Any],
        prepared_release_summaries: Mapping[tuple[str, str], dict[str, Any]] | None = None,
        transition_pending: bool | None = None,
    ) -> dict[str, Any]:
        """Build one bounded catalog row without expanding release closures."""

        channels = dict(channels)
        runtime_selections = tuple(sorted(runtime_channel.placements, key=lambda item: item.webspace_id))
        edition = runtime_channel.selected_edition
        local_beta = bool(edition and edition.source == "local_trial")
        local_beta_digests = {edition.release_digest} if local_beta else set()
        effective_installed = installation is not None or local_beta
        prerelease_following = bool(
            subscription and subscription.update_track == "prerelease"
        )
        effective = self._effective_release_from_state(
            application.application_id,
            channels=channels,
            subscription=subscription,
            subscriber_subnet_ref=subscriber_subnet_ref,
            include_release=False,
        )
        def read_release_summary(app_id: str, release_digest: str) -> dict[str, Any]:
            prepared = (prepared_release_summaries or {}).get((app_id, release_digest))
            if prepared is not None:
                return dict(prepared)
            return self.store.get_release_summary(app_id, release_digest)

        update_offer = self._update_offer(application.application_id, channels=channels,
            subscription=subscription, installation=installation, subscriber_subnet_ref=subscriber_subnet_ref,
            effective=effective, release_summary_reader=read_release_summary)
        update_available = update_offer["available"]
        release_cache: dict[str, dict[str, Any] | None] = {}

        def release_for(digest: str | None) -> dict[str, Any] | None:
            token = str(digest or "").strip()
            if not token:
                return None
            if token not in release_cache:
                try:
                    release_cache[token] = read_release_summary(
                        application.application_id, token
                    )
                except FileNotFoundError:
                    release_cache[token] = None
            return release_cache[token]

        installed_release = release_for(
            installation.installed_release_digest if installation else None
        )
        local_beta_releases = [
            release
            for digest in sorted(local_beta_digests)
            if (release := release_for(digest)) is not None
        ]
        local_beta_release = (
            local_beta_releases[0] if len(local_beta_releases) == 1 else None
        )
        installation_summary = None
        if installation is not None:
            value = installation.to_dict()
            installation_summary = {
                key: value[key]
                for key in (
                    "schema",
                    "installation_id",
                    "application_id",
                    "installed_release_digest",
                    "data_policy",
                    "status",
                    "revision",
                    "created_at",
                    "updated_at",
                )
                if key in value
            }
        operation_summary = None
        if operation is not None:
            value = operation
            operation_summary = {
                key: value[key]
                for key in (
                    "schema",
                    "operation_id",
                    "application_id",
                    "kind",
                    "status",
                    "revision",
                    "recovery_reason",
                    "release_digest",
                    "created_at",
                    "updated_at",
                )
                if key in value
            }
        return {
            "schema": "adaos.application.catalog_summary.v1",
            "application": application.to_dict(),
            "installed": effective_installed,
            "installation": installation_summary,
            "available": bool(channels.get("stable"))
            or application.visibility != "public",
            "update_available": update_available,
            "update_offer": update_offer,
            "pinned": bool(subscription and subscription.update_policy == "pinned"),
            "prerelease_following": prerelease_following,
            "use_prerelease": local_beta or prerelease_following,
            "local_beta_active": local_beta,
            "runtime_admission": self._runtime_admission(application.application_id, edition, installation,
                                                        transition_pending=transition_pending, channels=channels),
            "runtime_selections": [item.to_dict() for item in runtime_selections],
            "selected_edition": edition.to_dict() if edition else None,
            "edition_revision": runtime_channel.edition_revision,
            "placements_revision": runtime_channel.placements_revision,
            "auto_update_enabled": bool(
                subscription.update_policy == "auto_compatible"
                if subscription is not None
                else installation is not None
            ),
            "retired": application.lifecycle in {"retired", "archived"},
            "subscription": subscription.to_dict() if subscription else None,
            "channels": channels,
            "installed_release": installed_release,
            "local_beta_release": local_beta_release,
            "local_beta_releases": local_beta_releases,
            "active_release": release_for(edition.release_digest) if edition is not None else installed_release,
            "marketplace_release": release_for(channels.get("stable")),
            "prerelease_release": release_for(channels.get("prerelease")),
            "effective_release": effective,
            "operation": operation_summary,
        }

    def get_management_target(self, application_id: str, *, webspace_id: str) -> dict[str, Any]:
        """Fresh, host-scoped release identity for Setup and Placement reads.

        Unlike the catalog/detail model this does not discover other hosts,
        operations, managed projects, update offers or runtime admission trees.
        It is observation only; execution still uses its own admission fences.
        """
        with read_phase("management_identity"):
            application = self.store.get_application(application_id)
            try:
                installation = self.store.get_installation(application_id)
                if installation.status == "removed":
                    installation = None
            except FileNotFoundError:
                installation = None
        with read_phase("management_selection"):
            native = ApplicationRuntimeChannel(self.store.state_dir, application_id).read_snapshot()
            if native is not None:
                selection = native.placement(webspace_id)
            else:
                try:
                    selection = self.store.get_runtime_selection(webspace_id, application_id)
                except FileNotFoundError:
                    selection = None
        with read_phase("management_release"):
            installed_digest = installation.installed_release_digest if installation else None
            digest = selection.release_digest if selection else installed_digest
            if not digest:
                digest = (self.store.get_channels(application_id).get("channels") or {}).get("stable")
            release = self.store.get_release(application_id, digest).to_dict() if digest else None
        local_beta = bool(selection and selection.source == "local_trial")
        return {
            "application": application.to_dict(),
            "installed": installation is not None or local_beta,
            "installation": installation.to_dict() if installation else None,
            "runtime_selections": [selection.to_dict()] if selection else [],
            "management_runtime_selection": selection.to_dict() if selection else None,
            # Separate global observation; Setup's effective release above
            # remains bound to its actual host selection, not this header.
            "selected_edition": native.selected_edition.to_dict() if native and native.selected_edition else None,
            "edition_revision": native.edition_revision if native else None,
            "placements_revision": native.placements_revision if native else None,
            "placed_here": selection is not None,
            "active_release": release if selection or installation else None,
            "installed_release": release if digest == installed_digest else None,
            "local_beta_releases": [release] if local_beta and release else [],
            "marketplace_release": release if not selection and not installation else None,
        }

    def get_model(
        self,
        application_id: str,
        *,
        subscriber_subnet_ref: str | None = None,
        summary: bool = False,
        require_addressed: bool = False,
        _current_operations: Mapping[str, Any] | None = None,
        _release_summaries: Mapping[tuple[str, str], dict[str, Any]] | None = None,
        _include_relationships: bool = True,
        _catalog_runtime: tuple[ApplicationInstallation | None, RuntimeChannelSnapshot, bool] | None = None,
    ) -> dict[str, Any]:
        application = self.store.get_application(application_id)
        if _catalog_runtime is not None:
            installation, runtime_channel, transition_pending = _catalog_runtime
        else:
            try:
                installation = self.store.get_installation(application_id)
                if installation.status == "removed":
                    installation = None
            except FileNotFoundError:
                installation = None
            observe_channel = getattr(self.store, "observe_application_runtime_channel", None)
            transition_pending = None
            if callable(observe_channel):
                profile = {"require_addressed": True} if require_addressed else {}
                observation = observe_channel(application_id, **profile)
                runtime_channel = observation.snapshot
                transition_pending = observation.transition_pending
            else:
                # Explicit historical adapter, not the native selected-edition path.
                read_channel = getattr(self.store, "read_application_runtime_channel", None)
                if callable(read_channel):
                    runtime_channel = read_channel(application_id)
                else:
                    addressed = getattr(self.store, "list_application_runtime_selections", None)
                    values = addressed(application_id) if callable(addressed) else [
                        item for item in self.store.list_runtime_selections() if item.application_id == application_id]
                    runtime_channel = RuntimeChannelSnapshot.from_legacy(application_id, values)
        try:
            subscription = self.store.get_subscription(application_id)
        except FileNotFoundError:
            subscription = None
        if _current_operations is not None:
            operation = _current_operations.get(application_id)
        else:
            operation_profile = {"require_addressed": True} if require_addressed else {}
            operations = (self.store.latest_operation_summaries(application_id, **operation_profile) if summary
                          else self.store.list_operations(application_id, latest_only=True, **operation_profile))
            operation = operations[0] if operations else None
        reader = self._read_summary_model if summary else self._read_model
        observe_channels = (getattr(self.store, "observe_publisher_channels", None)
                            if require_addressed and not _include_relationships else None)
        reader_options = {}
        if callable(observe_channels):
            # The prepared page verifies its cut after hydrating the candidates.
            reader_options["channels"] = observe_channels(application)
        elif summary:
            reader_options["channels"] = self.store.get_channels(application_id).get("channels", {})
        if summary and _release_summaries is not None:
            reader_options["prepared_release_summaries"] = _release_summaries
        model = reader(
            application,
            installation=installation,
            subscription=subscription,
            runtime_channel=runtime_channel,
            operation=operation,
            subscriber_subnet_ref=subscriber_subnet_ref,
            transition_pending=transition_pending,
            **reader_options,
        )
        if summary or not _include_relationships:
            return model
        if application.kind == "project":
            owner = self.store.get_application(str(application.owner_application_id))
            model["owner_application"] = owner.to_dict()
            model["managed_projects"] = []
        else:
            model["owner_application"] = None
            project_summaries = []
            for project in self.store.list_managed_applications(
                application.application_id
            ):
                project_summaries.append(
                    {
                        "schema": "adaos.application.managed_project_summary.v1",
                        "application": project.to_dict(),
                        "installed": self._application_is_present(
                            project.application_id
                        ),
                    }
                )
            model["managed_projects"] = project_summaries
        return model

    def list_summary_models_for_ids(
        self, application_ids: Sequence[str], *, subscriber_subnet_ref: str | None = None,
        release_summaries: Mapping[tuple[str, str], dict[str, Any]] | None = None,
        include_operations: bool = True, require_addressed: bool = False,
    ) -> list[dict[str, Any]]:
        return self.list_catalog_models_for_ids(
            application_ids, subscriber_subnet_ref=subscriber_subnet_ref, release_summaries=release_summaries,
            summary=True, include_operations=include_operations, require_addressed=require_addressed,
        )

    def list_catalog_models_for_ids(
        self, application_ids: Sequence[str], *, subscriber_subnet_ref: str | None = None,
        release_summaries: Mapping[tuple[str, str], dict[str, Any]] | None = None,
        summary: bool = True, include_operations: bool = True, require_addressed: bool = False,
        runtime_sources: CatalogRuntimeSources | None = None,
    ) -> list[dict[str, Any]]:
        """Hydrate only the catalog page selected before model expansion.

        When requested, the latest-operation observation is scoped to these
        identities and read once for the page. The rich view verifies its
        exact native records in the same addressed observation.
        """
        if not application_ids:
            return []
        operations: dict[str, Any] = {}
        if include_operations:
            if summary:
                operations = {item["application_id"]: item for item in self.store.latest_operation_summaries(
                    application_ids=application_ids, require_addressed=require_addressed,
                )}
            else:
                operations = {item.application_id: item for item in self.store.list_latest_operations_for_ids(
                    application_ids, require_addressed=require_addressed,
                )}
        runtime_by_id = {}
        if runtime_sources is not None:
            pending_ids: set[str] = set()
            installations, snapshots = self.store.observe_catalog_runtime_sources(
                tuple(application_ids), runtime_sources, pending_application_ids=pending_ids,
            )
            installation_by_id = {row.application_id: row for row in installations}
            channel_by_id = {row.application_id: row for row in snapshots}
            runtime_by_id = {
                identity: (
                    installation_by_id.get(identity),
                    channel_by_id.get(identity) or RuntimeChannelSnapshot.from_legacy(identity, ()),
                    identity in pending_ids,
                )
                for identity in application_ids
            }
        return [
            self.get_model(
                application_id, subscriber_subnet_ref=subscriber_subnet_ref, summary=summary,
                require_addressed=require_addressed,
                _current_operations=operations, _release_summaries=release_summaries,
                _include_relationships=False, _catalog_runtime=runtime_by_id.get(application_id),
            )
            for application_id in application_ids
        ]

    def list_models(
        self,
        *,
        installed_only: bool = False,
        subscriber_subnet_ref: str | None = None,
        summary: bool = False,
        include_operations: bool = True,
        require_addressed: bool = False,
    ) -> list[dict[str, Any]]:
        subscriptions = {
            item.application_id: item for item in self.store.list_subscriptions()
        }
        read_installed_catalog = getattr(self.store, "observe_installed_catalog", None)
        read_channels = getattr(self.store, "runtime_channel_catalog_snapshot", None)
        pending_application_ids = (set() if callable(getattr(self.store, "observe_application_runtime_channel", None))
                                   else None)
        channel_options = ({"pending_application_ids": pending_application_ids}
                           if pending_application_ids is not None else {})
        if (installed_only or require_addressed) and callable(read_installed_catalog):
            if pending_application_ids is None:
                pending_application_ids = set()
            channel_scope = {} if installed_only else {"include_all_channels": True}
            installation_records, snapshots = read_installed_catalog(
                pending_application_ids=pending_application_ids, require_addressed=require_addressed, **channel_scope,
            )
            channels_by_app = {snapshot.application_id: snapshot for snapshot in snapshots}
        else:
            installation_records = self.store.list_installations()
            if callable(read_channels):
                snapshots, _ = read_channels(include_pending=False, **channel_options)
                channels_by_app = {snapshot.application_id: snapshot for snapshot in snapshots}
            else:
                legacy: dict[str, list[RuntimeSelection]] = {}
                for selection in self.store.list_runtime_selections():
                    legacy.setdefault(selection.application_id, []).append(selection)
                channels_by_app = {identity: RuntimeChannelSnapshot.from_legacy(identity, values)
                                   for identity, values in legacy.items()}
        installations = {item.application_id: item for item in installation_records if item.status != "removed"}
        installed_scope = None
        if installed_only:
            installed_scope = set(installations) | {identity for identity, snapshot in channels_by_app.items()
                if snapshot.selected_edition is not None and snapshot.selected_edition.source == "local_trial"}
        operations: dict[str, Any] = {}
        if include_operations:
            operation_profile = {"require_addressed": True} if require_addressed else {}
            if summary:
                scope = {"application_ids": installed_scope} if installed_scope is not None else {}
                operations = {item["application_id"]: item for item in
                              self.store.latest_operation_summaries(**scope, **operation_profile)}
            else:
                scoped_operations = getattr(self.store, "list_latest_operations_for_ids", None)
                current = (scoped_operations(installed_scope, **operation_profile)
                           if installed_scope is not None and callable(scoped_operations)
                           else self.store.list_operations(latest_only=True, **operation_profile))
                for operation in current:
                    operations.setdefault(operation.application_id, operation)
        channel_sets = self.store.list_channel_sets() if summary else {}
        models: list[dict[str, Any]] = []
        if installed_scope is not None:
            # The installed view already has exact identities. Do not hydrate
            # every unrelated catalog/managed-project declaration first.
            applications = []
            for identity in sorted(installed_scope):
                try:
                    applications.append(self.store.get_application(identity))
                except FileNotFoundError:
                    continue
        elif require_addressed:
            applications = self.store.observe_catalog_definitions()
        else:
            applications = self.store.list_applications()
        observe_publisher_channels = getattr(self.store, "observe_publisher_channels", None) if require_addressed else None
        for application in applications:
            installation = installations.get(application.application_id)
            subscription = subscriptions.get(application.application_id)
            runtime_channel = channels_by_app.get(application.application_id) or RuntimeChannelSnapshot.from_legacy(
                application.application_id, (),
            )
            if (
                installed_only
                and installation is None
                and not (runtime_channel.selected_edition and runtime_channel.selected_edition.source == "local_trial")
            ):
                continue
            reader = self._read_summary_model if summary else self._read_model
            reader_kwargs: dict[str, Any] = {}
            if summary:
                reader_kwargs["channels"] = dict(
                    channel_sets.get(application.application_id, {}).get("channels")
                    or {}
                )
            elif callable(observe_publisher_channels):
                reader_kwargs["channels"] = observe_publisher_channels(application)
            models.append(
                reader(
                    application,
                    installation=installation,
                    subscription=subscription,
                    runtime_channel=runtime_channel,
                    operation=operations.get(application.application_id),
                    subscriber_subnet_ref=subscriber_subnet_ref,
                    transition_pending=(application.application_id in pending_application_ids
                                        if pending_application_ids is not None else None),
                    **reader_kwargs,
                )
            )
        return models


__all__ = [
    "ApplicationExecutor",
    "ApplicationPlanConflict",
    "ApplicationService",
    "ApplicationServiceError",
]
