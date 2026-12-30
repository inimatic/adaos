"""Opaque browser launch references over existing owner facts.

The bounded process-local table holds *identity*, not policy decisions. A
restart merely requires reopening/renewing a context. Every lookup requires
the authenticated principal, the current materialization and the current
selected Application; the operation is authorized by the normal access gate.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import secrets
from threading import Lock
import time
from typing import Callable
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from adaos.domain.artifact_release import sha256_digest
from adaos.domain.invocation import (
    ApplicationExecutionIdentity, InvocationAdmissionError, InvocationLaunch, InvocationOrigin, InvocationPrincipal,
    valid_invocation_context_ref,
)
from adaos.services.artifact_pipeline.packages import (
    ContentAddressedPackageStore, PackageVerificationError,
)
from adaos.services.scenario.invocation_surfaces import MaterializedLauncher
from adaos.services.yjs.projection_convergence import InvocationPublicationCut, MaterializationLaunchObservation
from .invocation_authority import ApplicationInvocationAuthority, SelectedAuthority
from .read_observation import observe_read, read_phase


CONTEXT_SCHEMA = "adaos.invocation.context_ref.v1"
_MAX_UI_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class IssuedInvocationContext:
    ref: str
    expires_at: float
    launch: InvocationLaunch

    def to_dict(self) -> dict:
        origin = self.launch.origin
        return {
            "schema": CONTEXT_SCHEMA,
            "invocation_context_ref": self.ref,
            "expires_at": self.expires_at,
            "application_id": self.launch.application.application_id,
            "application_release_digest": self.launch.application.release_digest,
            "webspace_id": origin.webspace_id,
            "scenario_id": origin.scenario_id,
            "projection_generation": origin.materialization_generation,
            "modal_id": origin.modal_ref,
            "launcher_id": origin.launcher_ref,
        }


@dataclass(frozen=True, slots=True)
class _Entry:
    authority_namespace: str
    expires_mono: float
    launch: InvocationLaunch


class InvocationContextReferences:
    """Bounded, expiring opaque lookup references, scoped to a Core authority.

    Only a hash of the reference is retained. Check principal and current
    owner facts independently of this table. Reads never extend its expiry.
    """

    def __init__(self, *, max_entries: int = 4096, ttl_seconds: float = 300,
                 monotonic: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time):
        if not 1 <= max_entries <= 65536 or not 0 < ttl_seconds <= 900:
            raise ValueError("invalid context reference limits")
        self._max = max_entries
        self._ttl = ttl_seconds
        self._clock = monotonic
        self._wall = wall
        self._lock = Lock()
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    def issue(self, namespace: str, launch: InvocationLaunch, *, expires_at: float | None = None) -> IssuedInvocationContext:
        ttl = self._ttl
        wall_now = self._wall()
        if expires_at is not None:
            ttl = min(ttl, expires_at - wall_now)
        if ttl <= 0:
            raise InvocationAdmissionError("not_authorized", "launch_session_expired")
        token = "ic.v1." + secrets.token_urlsafe(32)
        key = sha256_digest(token.encode("ascii"))
        now = self._clock()
        with self._lock:
            # Insertion order is sufficient for bounded eviction; expiry is
            # always checked individually on read (session limits may differ).
            self._entries[key] = _Entry(namespace, now + ttl, launch)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
        return IssuedInvocationContext(token, wall_now + ttl, launch)

    def lookup(self, token: str, namespace: str, principal: InvocationPrincipal) -> InvocationLaunch:
        if not valid_invocation_context_ref(token):
            raise InvocationAdmissionError("context_missing", "launch_reference_invalid")
        key = sha256_digest(token.encode("ascii"))
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.authority_namespace != namespace:
                raise InvocationAdmissionError("context_stale", "launch_reference_unavailable")
            if self._clock() >= entry.expires_mono:
                self._entries.pop(key, None)
                raise InvocationAdmissionError("context_stale", "launch_reference_expired")
            launch = entry.launch
            if (
                launch.actor != principal.actor or launch.subject != principal.subject
                or launch.session_ref != principal.session_ref
            ):
                raise InvocationAdmissionError("not_authorized", "launch_principal_mismatch")
            return launch


_REFERENCES = InvocationContextReferences()


def _observe(*args, **kwargs) -> MaterializationLaunchObservation:
    from adaos.services.scenario.webspace_runtime import observe_invocation_materialization
    return observe_invocation_materialization(*args, **kwargs)


class InvocationContextService:
    def __init__(
        self, state_dir: Path, *,
        authority: ApplicationInvocationAuthority | None = None,
        references: InvocationContextReferences | None = None,
        observe: Callable[..., MaterializationLaunchObservation] = _observe,
    ):
        self.state_dir = Path(state_dir).absolute()
        self.namespace = str(self.state_dir)
        self.authority = authority or ApplicationInvocationAuthority(self.state_dir)
        self.references = references if references is not None else _REFERENCES
        self.observe = observe

    @staticmethod
    def _check_subject(observation: MaterializationLaunchObservation, principal: InvocationPrincipal) -> None:
        if observation.guest_shared:
            return
        if principal.subject.kind != "user" or observation.user_id != principal.subject.id:
            raise InvocationAdmissionError("not_authorized", "materialization_subject_mismatch")

    def _recheck_launch_authority(
        self, identity: ApplicationExecutionIdentity, observation: MaterializationLaunchObservation,
    ) -> SelectedAuthority:
        runtime_digest = observation.runtime_authority_digest
        if runtime_digest is not None:
            application_id = observation.application_id
            release_digest = observation.application_release_digest
            if not application_id or not release_digest:
                raise InvocationAdmissionError("context_stale", "materialization_changed")
            if (application_id, release_digest) == (identity.application_id, identity.release_digest):
                return self.authority.recheck(identity, materialization=(observation.scenario_id, runtime_digest))
            self.authority.require_materialized_scenario(
                observation.webspace_id, observation.scenario_id, application_id, release_digest, runtime_digest,
            )
        return self.authority.recheck(identity)

    def _verify_launcher_package(self, selected: SelectedAuthority, launcher: MaterializedLauncher) -> None:
        # The logical launcher must be declared by the exact Application and
        # rendered by one of its *owned* packages, not some dependency that
        # merely happened to export a similar launcher name.
        packages = [
            package for package in selected.release.project_release.components
            if package.key == launcher.component_ref
        ]
        if len(packages) != 1:
            raise InvocationAdmissionError("authority_invalid", "launcher_component_not_owned")
        package = packages[0]
        try:
            archive, verified = ContentAddressedPackageStore(
                self.state_dir / "artifact_pipeline/packages"
            ).read_verified(package.digest)
            if verified.ref != package or "webui.json" not in verified.file_names:
                raise InvocationAdmissionError("binding_mismatch", "launcher_package_mismatch")
            with ZipFile(BytesIO(archive)) as bundle:
                if bundle.getinfo("webui.json").file_size > _MAX_UI_BYTES:
                    raise InvocationAdmissionError("binding_unavailable", "launcher_ui_too_large")
                source = bundle.read("webui.json")
            if sha256_digest(source) != launcher.ui_source_digest:
                raise InvocationAdmissionError("context_stale", "launcher_ui_package_changed")
            ui = json.loads(source.decode("utf-8-sig"))
            catalog = ui.get("catalog") or {}
            apps = ui.get("apps") or catalog.get("apps") or []
            modals = (ui.get("registry") or {}).get("modals") or {}
            if (
                not isinstance(apps, list) or not isinstance(modals, dict)
                or launcher.declared_modal_id not in modals
                or sum(
                    isinstance(item, dict) and item.get("id") == launcher.presentation_ref
                    and item.get("launchModal") == launcher.declared_modal_id
                    for item in apps
                ) != 1
            ):
                raise InvocationAdmissionError("authority_invalid", "launcher_not_declared_by_package")
        except InvocationAdmissionError:
            raise
        except (OSError, PackageVerificationError, BadZipFile, ValueError, TypeError, KeyError, AttributeError) as exc:
            raise InvocationAdmissionError("binding_unavailable", "launcher_package_unavailable") from exc

    @observe_read("application.invocation_context_issue")
    def issue(
        self, principal: InvocationPrincipal, *,
        webspace_id: str, generation: str, scenario_id: str,
        modal_id: str | None = None, launcher_id: str | None = None,
        claimed_application_id: str | None = None, claimed_release_digest: str | None = None,
        session_expires_at: float | None = None,
        expected_publication: InvocationPublicationCut | None = None,
    ) -> IssuedInvocationContext:
        publication_scope = {"expected_publication": expected_publication} if expected_publication is not None else {}
        with read_phase("launch_surface"):
            observation = self.observe(
                webspace_id, generation, scenario_id, modal_id=modal_id, launcher_id=launcher_id,
                **publication_scope,
            )
        self._check_subject(observation, principal)
        materialization = None
        if observation.launcher is not None:
            presentation = observation.launcher.presentation_ref
            selected = self.authority.presentation(webspace_id, presentation)
            with read_phase("launcher_package"):
                self._verify_launcher_package(selected, observation.launcher)
        else:
            presentation = f"scenario:{scenario_id}"
            if not observation.application_id or not observation.application_release_digest:
                raise InvocationAdmissionError("context_missing", "materialized_application_missing")
            if observation.runtime_authority_digest is not None:
                materialization = (scenario_id, observation.runtime_authority_digest)
            selected = self.authority.presentation(
                webspace_id, presentation,
                materialized_application_id=observation.application_id,
                materialized_release_digest=observation.application_release_digest,
                materialization=materialization,
            )
        self._check_claims(selected, claimed_application_id, claimed_release_digest)
        origin = InvocationOrigin(
            webspace_id=webspace_id, scenario_id=scenario_id, presentation_ref=presentation,
            materialization_generation=generation, materialization_digest=observation.materialization_digest,
            launch_id="launch:" + uuid4().hex,
            modal_ref=observation.launcher.modal_id if observation.launcher else None,
            launcher_ref=observation.launcher.launcher_id if observation.launcher else None,
        )
        launch = InvocationLaunch(principal.actor, principal.subject, principal.session_ref, selected.identity, origin)
        # A bound scenario selection has already verified the published native
        # authority digest. Recheck the resolver after native I/O in every case.
        with read_phase("launch_surface_recheck"):
            latest = self.observe(
                webspace_id, generation, scenario_id, modal_id=origin.modal_ref, launcher_id=origin.launcher_ref,
                **publication_scope,
            )
        if latest.materialization_digest != observation.materialization_digest:
            raise InvocationAdmissionError("context_stale", "materialization_changed")
        if materialization is None:
            # A modal package verification can outlast the initial selection.
            self._recheck_launch_authority(selected.identity, latest)
        return self.references.issue(self.namespace, launch, expires_at=session_expires_at)

    @staticmethod
    def _check_claims(selected: SelectedAuthority, app_id: str | None, release_digest: str | None) -> None:
        if app_id is not None and app_id != selected.identity.application_id:
            raise InvocationAdmissionError("authority_invalid", "application_claim_mismatch")
        if release_digest is not None and release_digest != selected.identity.release_digest:
            raise InvocationAdmissionError("authority_invalid", "release_claim_mismatch")

    def resolve(
        self, ref: str, principal: InvocationPrincipal, *,
        webspace_id: str, claimed_scenario_id: str | None = None,
        claimed_generation: str | None = None,
        claimed_application_id: str | None = None, claimed_release_digest: str | None = None,
    ) -> tuple[InvocationLaunch, SelectedAuthority]:
        launch = self.references.lookup(ref, self.namespace, principal)
        origin = launch.origin
        if (
            origin.webspace_id != webspace_id
            or claimed_scenario_id is not None and claimed_scenario_id != origin.scenario_id
            or claimed_generation is not None and claimed_generation != origin.materialization_generation
        ):
            raise InvocationAdmissionError("authority_invalid", "launch_scope_mismatch")
        observed = self.observe(
            webspace_id, origin.materialization_generation, origin.scenario_id,
            modal_id=origin.modal_ref, launcher_id=origin.launcher_ref,
        )
        self._check_subject(observed, principal)
        if observed.materialization_digest != origin.materialization_digest:
            raise InvocationAdmissionError("context_stale", "materialization_changed")
        selected = self._recheck_launch_authority(launch.application, observed)
        self._check_claims(selected, claimed_application_id, claimed_release_digest)
        return launch, selected
