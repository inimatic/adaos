"""Addressed owner reads for the local Application invocation profile.

Initial presentation discovery uses APREG; current selection, release and
admission still belong to their existing owners. Component discovery for a
shared dependency resolves a *provider*, never a new invoking Application.
No function here grants an operation or falls back to a DEV/Stable heuristic.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Any, Mapping

from adaos.domain.application import ApplicationRelease, RuntimeSelection, SelectedRuntimeEdition
from adaos.domain.artifact_release import ArtifactPackageRef
from adaos.domain.invocation import (
    ApplicationEditionExecutionIdentity, ApplicationExecutionIdentity, InvocationAdmissionError, RuntimeClosureProviderIdentity,
)
from adaos.services.application_registry_projection import ApplicationRegistryProjectionError
from .lifecycle import matches_active_installation, observe_runtime_admission
from .read_observation import observe_read, read_phase
from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict, RuntimeChannelObservation, RuntimeChannelSnapshot
from .runtime_selection import (
    InstalledApplicationAuthority, RuntimeAuthorityObservation, _observe_implicit_installation_channel,
    _runtime_authority_observation,
)
from .store import ApplicationStore, ApplicationStoreError
from .trial_runtime import TrialRuntimeUnavailable


@dataclass(frozen=True, slots=True)
class SelectedAuthority:
    identity: ApplicationExecutionIdentity
    selection: RuntimeSelection
    release: ApplicationRelease
    # Detached private declaration; never carried into the envelope.
    interface: Mapping[str, Any]
    application_title: str

    def runtime_context(self) -> dict[str, Any]:
        """Compatibility shape for the *same* Application access evaluator."""
        return {
            "application_id": self.identity.application_id,
            "release_digest": self.identity.release_digest,
            "permission_profile_digest": self.identity.permission_profile_digest,
            "installation_revision": self.identity.installation_revision,
            "runtime_selection": self.selection.to_dict(),
            "release": self.release,
        }


@dataclass(frozen=True, slots=True)
class ClosureAuthority:
    identity: RuntimeClosureProviderIdentity


@dataclass(frozen=True, slots=True)
class SelectedEditionAuthority:
    """Verified logical provider facts; never the invoking principal/scope."""
    identity: ApplicationEditionExecutionIdentity
    edition: SelectedRuntimeEdition
    release: ApplicationRelease
    interface: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ComponentRequirement:
    package: ArtifactPackageRef
    provider: SelectedAuthority | SelectedEditionAuthority | ClosureAuthority

    @property
    def component_ref(self) -> str:
        return self.package.key

    @property
    def package_digest(self) -> str:
        return self.package.digest

    @property
    def version(self) -> str:
        return self.package.version


_OWNER_ERRORS = (
    ApplicationStoreError, ApplicationRegistryProjectionError, RuntimeChannelConflict,
    OSError, ValueError, sqlite3.DatabaseError,
)


class ApplicationInvocationAuthority:
    """Read the exact current facts, without caching an authority decision."""

    def __init__(self, state_dir: Path, *, store: ApplicationStore | None = None):
        self.state_dir = Path(state_dir)
        self.store = store or ApplicationStore(self.state_dir)
        self.navigation = self.store._navigation_projection()

    def selected(
        self, webspace_id: str, application_id: str, *, release_digest: str | None = None,
        materialization: tuple[str, str] | None = None,
    ) -> SelectedAuthority:
        try:
            # A selected runtime must have a transaction-owning channel. The
            # migration-only JSON/installed fallback cannot provide this lease.
            with read_phase("native_channel"):
                channel = ApplicationRuntimeChannel(self.state_dir, application_id).observe_snapshot()
            snapshot = channel.snapshot
            selection = snapshot.placement(webspace_id) if snapshot is not None else None
            if snapshot is None or selection is None:
                raise InvocationAdmissionError("context_stale", "selection_missing")
            if release_digest is not None and selection.release_digest != release_digest:
                raise InvocationAdmissionError("context_stale", "selection_release_changed")
            # Selection and transition state belong to the same channel cut.
            # The executing worker acquires its own current native lease.
            return self._observe_placement_authority(
                selection, snapshot.placement_generation(webspace_id),
                transition_pending=channel.transition_pending,
                materialization=(channel, *materialization) if materialization is not None else None,
            )
        except InvocationAdmissionError:
            raise
        except _OWNER_ERRORS as exc:
            raise InvocationAdmissionError("authority_invalid", "owner_read_unavailable") from exc

    def _observe_placement_authority(
        self, selection: RuntimeSelection, placement_generation: int | None, *,
        transition_pending: bool,
        materialization: tuple[RuntimeChannelObservation, str, str] | None = None,
    ) -> SelectedAuthority:
        if placement_generation is None:
            raise InvocationAdmissionError("authority_invalid", "placement_generation_unavailable")
        release, interface, facts, application_title = self._verified_release_facts(
            selection, transition_pending=transition_pending, materialization=materialization,
        )
        identity = ApplicationExecutionIdentity(
            **facts, webspace_id=selection.webspace_id, selection_revision=selection.revision,
            placement_generation=placement_generation,
        )
        return SelectedAuthority(identity, selection, release, interface, application_title)

    def _observe_edition_authority(
        self, edition: SelectedRuntimeEdition, *, transition_pending: bool,
    ) -> SelectedEditionAuthority:
        release, interface, facts, _ = self._verified_release_facts(edition, transition_pending=transition_pending)
        identity = ApplicationEditionExecutionIdentity(**facts, edition_revision=edition.revision)
        return SelectedEditionAuthority(identity, edition, release, interface)

    @observe_read("application.invocation_release_authority")
    def _verified_release_facts(
        self, selection: RuntimeSelection | SelectedRuntimeEdition, *, transition_pending: bool,
        materialization: tuple[RuntimeChannelObservation, str, str] | None = None,
    ):
        """The same exact release/admission law for scoped and logical owner identities."""
        application_id = selection.application_id
        workspace = selection.runtime_root_ref == "workspace"
        application = None
        # A Trial verifies its own exact current definition before the release.
        if not workspace:
            with read_phase("trial_application_definition", measure_thread_cpu=True):
                application = self.store.get_application(application_id)
                if application.application_id != application_id:
                    raise InvocationAdmissionError("authority_invalid", "application_identity_mismatch")
        scenario_id = materialization[1] if materialization is not None else None
        with read_phase("release_source", measure_thread_cpu=True):
            source = self.store.observe_release_interface_source(
                application_id, selection.release_digest, scenario_id=scenario_id,
            )
        release = source.release
        with read_phase("release_interface", measure_thread_cpu=True):
            interface = self.navigation.release_interface(
                application_id, selection.release_digest, current_source=True, require_ready=True,
            )
        if interface is None:
            raise InvocationAdmissionError("authority_invalid", "release_interface_unavailable")
        # A prepared stat or self-digest is not the source's byte witness.
        if (
            interface["application_id"] != application_id
            or interface["release_digest"] != selection.release_digest
            or interface["source_record_digest"] != source.record_digest
            or interface["permission_profile_digest"] != release.permission_profile_digest
        ):
            raise InvocationAdmissionError("authority_invalid", "release_interface_mismatch")
        if interface["entrypoint_status"] == "invalid":
            raise InvocationAdmissionError("authority_invalid", "release_interface_invalid")
        if (selection.runtime_root_ref != "workspace"
                and selection.runtime_root_ref != f"trial:{release.accepted_candidate_id}"):
            raise InvocationAdmissionError("authority_invalid", "trial_candidate_mismatch")
        try:
            with read_phase("installation", measure_thread_cpu=True):
                installation = self.store.get_installation(application_id)
        except FileNotFoundError:
            installation = None
        exact_installation = installation if matches_active_installation(installation, selection.release_digest) else None
        if selection.source == "stable_installation" and exact_installation is None:
            raise InvocationAdmissionError("context_stale", "installation_changed")
        if workspace and exact_installation is not None:
            with read_phase("workspace_application_definition", measure_thread_cpu=True):
                application = self.store.get_application(application_id)
        with read_phase("runtime_admission", measure_thread_cpu=True):
            if workspace:
                # The exact installation and channel fence admit this runtime.
                # Publication channels classify its release on lifecycle surfaces.
                admitted = exact_installation is not None and not transition_pending
            else:
                admission = observe_runtime_admission(
                    self.state_dir, selection, store=self.store, installation=installation,
                    transition_pending=transition_pending,
                )
                admitted = admission.get("admission") in {"admitted", "expiring"}
        if not admitted or application is None:
            raise InvocationAdmissionError("authority_invalid", "runtime_admission_unavailable")
        if materialization is not None:
            channel, _, materialized_digest = materialization
            component = source.component
            if not isinstance(selection, RuntimeSelection) or component is None:
                raise InvocationAdmissionError("authority_invalid", "materialization_scope_mismatch")
            observed = RuntimeAuthorityObservation(
                selection, channel, component, installation if workspace else None, selection.webspace_id,
            )
            if not component.member or observed.digest != materialized_digest:
                raise InvocationAdmissionError("context_stale", "materialization_changed")
        return release, interface, {
            "application_id": application_id, "release_digest": selection.release_digest,
            "permission_profile_digest": release.permission_profile_digest,
            "release_interface_digest": str(interface["descriptor_digest"]),
            "runtime_root_ref": selection.runtime_root_ref, "runtime_source": selection.source,
            "installation_id": exact_installation.installation_id if exact_installation else None,
            "installation_revision": exact_installation.revision if exact_installation else None,
        }, application.display["title"]

    def selected_edition(self, application_id: str, *, release_digest: str | None = None) -> SelectedEditionAuthority:
        """Read one current native logical provider, not a presentation launch."""
        try:
            channel = ApplicationRuntimeChannel(self.state_dir, application_id).observe_snapshot()
            snapshot = channel.snapshot
            edition = snapshot.selected_edition if snapshot is not None else None
            if edition is None:
                raise InvocationAdmissionError("binding_unavailable", "selected_edition_missing")
            if release_digest is not None and edition.release_digest != release_digest:
                raise InvocationAdmissionError("context_stale", "edition_release_changed")
            return self._observe_edition_authority(edition, transition_pending=channel.transition_pending)
        except InvocationAdmissionError:
            raise
        except _OWNER_ERRORS as exc:
            raise InvocationAdmissionError("authority_invalid", "owner_read_unavailable") from exc

    def recheck(
        self, identity: ApplicationExecutionIdentity, *, materialization: tuple[str, str] | None = None,
    ) -> SelectedAuthority:
        """Verify the expected caller and optionally its scenario and runtime authority digest."""
        current = self.selected(
            identity.webspace_id, identity.application_id, release_digest=identity.release_digest,
            materialization=materialization,
        )
        if current.identity != identity:
            raise InvocationAdmissionError("context_stale", "application_runtime_changed")
        return current

    def require_materialized_scenario(
        self, webspace_id: str, scenario_id: str, application_id: str, release_digest: str, runtime_digest: str,
    ) -> None:
        """Check the rendered host of a launcher whose declaring Application is separate."""
        try:
            owner = ApplicationRuntimeChannel(self.state_dir, application_id)
            with read_phase("native_channel"):
                channel = owner.observe_snapshot()
            snapshot = channel.snapshot
            authority = snapshot.placement(webspace_id) if snapshot is not None else None
            installation = None
            if authority is None:
                installation = self.store.get_installation(application_id)
                if installation.status != "active" or installation.installed_release_digest != release_digest:
                    raise InvocationAdmissionError("context_stale", "materialization_changed")
                if snapshot is None:
                    channel = _observe_implicit_installation_channel(self.store, installation, webspace_id)
                authority = InstalledApplicationAuthority(application_id, release_digest, webspace_id)
            if authority.release_digest != release_digest:
                raise InvocationAdmissionError("context_stale", "materialization_changed")
            component = self.store.observe_release_component(
                application_id, release_digest, kind="scenario", artifact_id=scenario_id,
            )
            observed = _runtime_authority_observation(
                self.store, authority, channel, component, webspace_id, installation=installation,
            )
            if (observed.digest != runtime_digest
                    or observed.admission(self.state_dir, self.store).get("admission") not in {"admitted", "expiring"}):
                raise InvocationAdmissionError("context_stale", "materialization_changed")
        except (FileNotFoundError, TrialRuntimeUnavailable) as exc:
            raise InvocationAdmissionError("context_stale", "materialization_changed") from exc
        except _OWNER_ERRORS as exc:
            raise InvocationAdmissionError("authority_invalid", "owner_read_unavailable") from exc

    def recheck_edition(self, identity: ApplicationEditionExecutionIdentity) -> SelectedEditionAuthority:
        current = self.selected_edition(identity.application_id, release_digest=identity.release_digest)
        if current.identity != identity:
            raise InvocationAdmissionError("context_stale", "application_edition_changed")
        return current

    def _recheck_for_execution(
        self, identity: ApplicationExecutionIdentity | ApplicationEditionExecutionIdentity,
        leased_snapshot: RuntimeChannelSnapshot | None,
    ) -> SelectedAuthority | SelectedEditionAuthority:
        """Recheck release and dynamic admission while the channel lease is held."""
        is_edition = isinstance(identity, ApplicationEditionExecutionIdentity)
        if leased_snapshot is None:
            return self.recheck_edition(identity) if is_edition else self.recheck(identity)
        try:
            if leased_snapshot.application_id != identity.application_id:
                raise InvocationAdmissionError("authority_invalid", "leased_application_mismatch")
            if is_edition:
                edition = leased_snapshot.selected_edition
                if edition is None:
                    raise InvocationAdmissionError("binding_unavailable", "selected_edition_missing")
                current = self._observe_edition_authority(edition, transition_pending=False)
                stale_reason = "application_edition_changed"
            else:
                selection = leased_snapshot.placement(identity.webspace_id)
                if selection is None:
                    raise InvocationAdmissionError("context_stale", "selection_missing")
                current = self._observe_placement_authority(
                    selection, leased_snapshot.placement_generation(identity.webspace_id), transition_pending=False,
                )
                stale_reason = "application_runtime_changed"
            if current.identity != identity:
                raise InvocationAdmissionError("context_stale", stale_reason)
            return current
        except InvocationAdmissionError:
            raise
        except _OWNER_ERRORS as exc:
            raise InvocationAdmissionError("authority_invalid", "owner_read_unavailable") from exc

    @staticmethod
    def presents(selected: SelectedAuthority, presentation_ref: str) -> bool:
        # Legacy releases have no frozen entrypoint declaration and cannot
        # issue this profile's new launch references. Their explicit
        # compatibility ingress is separate and must be measured as such.
        return selected.interface["entrypoint_status"] == "exact" and any(
            item["presentation_ref"] == presentation_ref for item in selected.interface["entrypoints"]
        )

    def presentation(
        self, webspace_id: str, presentation_ref: str, *,
        materialized_application_id: str | None = None,
        materialized_release_digest: str | None = None,
        materialization: tuple[str, str] | None = None,
    ) -> SelectedAuthority:
        """Resolve a Core-observed presentation, not arbitrary client claims.

        An exact materialization owner can be used directly. Modal launcher
        discovery without an exact owner uses the addressed presentation index
        and must yield a single current frozen entrypoint.
        """
        if (materialized_application_id is None) != (materialized_release_digest is None):
            raise InvocationAdmissionError("authority_invalid", "incomplete_materialization_owner")
        if materialization is not None and (
            materialized_application_id is None or presentation_ref != f"scenario:{materialization[0]}"
        ):
            raise InvocationAdmissionError("authority_invalid", "materialization_scope_mismatch")
        if materialized_application_id is not None:
            selected = self.selected(
                webspace_id, materialized_application_id, release_digest=materialized_release_digest,
                materialization=materialization,
            )
            if not self.presents(selected, presentation_ref):
                raise InvocationAdmissionError("authority_invalid", "presentation_not_declared")
            return selected
        try:
            applications = self.navigation.lookup(presentation_ref, runtime=True)
        except _OWNER_ERRORS as exc:
            raise InvocationAdmissionError("authority_invalid", "presentation_index_unavailable") from exc
        if applications is None:
            raise InvocationAdmissionError("authority_invalid", "presentation_index_unprepared")
        if len(applications) > 128:
            raise InvocationAdmissionError("context_ambiguous", "presentation_candidates_exceeded")
        candidates: list[SelectedAuthority] = []
        for application_id in applications:
            try:
                selected = self.selected(webspace_id, application_id)
            except InvocationAdmissionError as exc:
                if exc.reason == "selection_missing":
                    continue
                raise
            if self.presents(selected, presentation_ref):
                candidates.append(selected)
        if len(candidates) != 1:
            raise InvocationAdmissionError(
                "context_ambiguous" if candidates else "context_missing",
                "presentation_owner_ambiguous" if candidates else "presentation_owner_missing",
            )
        return candidates[0]

    @staticmethod
    def _owned_requirement(provider: SelectedAuthority | SelectedEditionAuthority, component_ref: str,
                           expected: Mapping[str, Any]) -> ComponentRequirement:
        packages = [
            package for package in provider.release.project_release.components
            if package.key == component_ref and package.digest == expected["package_digest"]
            and package.version == expected["version"]
        ]
        if len(packages) != 1:
            raise InvocationAdmissionError("binding_mismatch", "provider_package_not_declared")
        return ComponentRequirement(packages[0], provider)

    def component(
        self, selected: SelectedAuthority, component_ref: str, *, workspace_root: Path | None = None,
    ) -> ComponentRequirement:
        """Resolve an exact package from the invoking release closure.

        Shared provider selection is Application-wide, not a requirement
        that the caller or provider has any particular desktop placement.
        The exact native edition revision is its execution fence.
        """
        owned = [item for item in selected.interface["components"] if item["component_ref"] == component_ref]
        dependencies = [item for item in selected.interface["dependencies"] if item["component_ref"] == component_ref]
        if owned and dependencies or len(owned) > 1 or len(dependencies) > 1:
            raise InvocationAdmissionError("binding_mismatch", "release_component_ambiguous")
        if owned:
            return self._owned_requirement(selected, component_ref, owned[0])
        if not dependencies:
            raise InvocationAdmissionError("not_authorized", "component_outside_release")
        expected = dependencies[0]
        if workspace_root is not None:
            from .invocation_closure import observe_runtime_closure_dependency

            closure = observe_runtime_closure_dependency(selected, component_ref, workspace_root)
            if closure is not None:
                provider, package = closure
                return ComponentRequirement(package, ClosureAuthority(provider))
        if selected.identity.runtime_root_ref != "workspace":
            # A Trial must use its own admitted closure; never execute a
            # production or other Trial copy just because it has the same id.
            raise InvocationAdmissionError("binding_unavailable", "trial_dependency_binding_missing")

        def observe_candidates():
            try:
                return self.navigation.component_candidates(component_ref, installed_compatibility=False,
                                                            include_placements=False)
            except _OWNER_ERRORS as exc:
                raise InvocationAdmissionError("binding_unavailable", "provider_index_unavailable") from exc

        indexed = observe_candidates()
        if indexed is None:
            raise InvocationAdmissionError("binding_unavailable", "provider_index_unprepared")
        candidates = tuple(item for item in indexed.selected_editions if item.runtime_root_ref == "workspace")
        if len(candidates) > 128:
            raise InvocationAdmissionError("binding_unavailable", "provider_candidates_exceeded")
        providers: list[SelectedEditionAuthority] = []
        for candidate in candidates:
            provider = self.selected_edition(candidate.application_id, release_digest=candidate.release_digest)
            if provider.edition != candidate:
                raise InvocationAdmissionError("binding_unavailable", "provider_edition_changed")
            if any(
                item["component_ref"] == component_ref
                and item["package_digest"] == expected["package_digest"]
                and item["version"] == expected["version"]
                for item in provider.interface["components"]
            ):
                providers.append(provider)
        if not self.navigation.catalog_cut_current(indexed.generation, epoch_id=indexed.epoch_id):
            # Another Application edit or Desktop placement may have advanced
            # the catalog while the exact Workspace editions stayed current.
            if len(providers) == 1:
                providers[0] = self.recheck_edition(providers[0].identity)
            current = observe_candidates()
            if (current is None or current.epoch_id != indexed.epoch_id
                    or tuple(item for item in current.selected_editions
                             if item.runtime_root_ref == "workspace") != candidates):
                raise InvocationAdmissionError("binding_unavailable", "provider_index_changed")
        if len(providers) != 1:
            # The historical no-lock profile still requires a selected
            # exact Workspace owner; an arbitrary unplaced slot is not proof.
            raise InvocationAdmissionError(
                "binding_unavailable", "provider_ambiguous" if providers else "exact_provider_missing",
            )
        return self._owned_requirement(providers[0], component_ref, expected)
