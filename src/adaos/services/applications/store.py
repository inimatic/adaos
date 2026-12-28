from __future__ import annotations

import base64
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
import copy
from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import json
import logging
import os
from pathlib import Path
import time
import threading
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Mapping, TypeVar

from adaos.domain.application import (
    Application,
    ApplicationInstallation,
    ApplicationOperation,
    ApplicationRelease,
    ApplicationReleaseExpectation,
    ApplicationSubscription,
    RuntimeSelection,
    SelectedRuntimeEdition,
    TrialAccessGrant,
)
from adaos.domain.application_access import (
    ApplicationAccessGrant,
    ApplicationPermissionProfile,
    ApplicationRoleDeclaration,
    canonical_payload_digest,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock

from .read_observation import observe_read, read_phase
from .registry_source_validation import ApplicationRecordFact, InstallationProjectionRecord, NativeSourceValidation

if TYPE_CHECKING:
    from .registry_catalog import CatalogRuntimeSources, DesktopInstallationFact
    from .registry_channel_set_sources import ChannelSetSource
    from .registry_grants import AccessGrantReference, GrantReferenceSource
    from .registry_owner_operations import OperationSource, PreparedOperationSource
    from .registry_runtime_channel_sources import RuntimeChannelCatalogPreparation
    from .runtime_channel import RuntimeChannelObservation, RuntimeChannelSnapshot, RuntimePlacementReceipt


_log = logging.getLogger(__name__)
_SLOW_ENTRYPOINT_COMPATIBILITY_SCAN_MS = 250.0


class ApplicationStoreError(RuntimeError):
    pass


class ApplicationRevisionConflict(ApplicationStoreError):
    def __init__(self, *, expected: int, observed: int) -> None:
        super().__init__(
            f"application state revision conflict: expected {expected}, observed {observed}"
        )
        self.expected = expected
        self.observed = observed


class ApplicationChannelConflict(ApplicationStoreError):
    def __init__(self, *, expected: str | None, observed: str | None) -> None:
        super().__init__(
            "application channel conflict: "
            f"expected {expected or '<absent>'}, observed {observed or '<absent>'}"
        )
        self.expected = expected
        self.observed = observed


@dataclass(frozen=True, slots=True)
class ReleaseComponentObservation:
    """Exact immutable component membership and the verified source bytes."""

    application_id: str
    release_digest: str
    component_ref: str
    source_bytes_digest: str
    lifecycle: str
    accepted_candidate_id: str
    member: bool
    runtime_entrypoint: bool | None = None


@dataclass(frozen=True, slots=True)
class ReleaseInterfaceSource:
    release: ApplicationRelease
    record_digest: str
    component: ReleaseComponentObservation | None


@dataclass(frozen=True, slots=True)
class ReleaseAccessDeclarations:
    permission_profile: ApplicationPermissionProfile
    application_roles: tuple[ApplicationRoleDeclaration, ...]
    version: str

    @classmethod
    def from_release(cls, release: ApplicationRelease) -> ReleaseAccessDeclarations:
        return cls(release.permission_profile, release.application_roles, release.project_release.version)


@dataclass(frozen=True, slots=True)
class _ParsedReleaseEntry:
    """Detached access data and full verification have separate parsed forms."""

    application_id: str
    release_digest: str
    byte_count: int
    release: ApplicationRelease | None = None
    declarations: ReleaseAccessDeclarations | None = None
    record_digest: str | None = None


_T = TypeVar("_T")
_VERIFIED_RELEASE_CACHE: OrderedDict[tuple[str, bytes], _ParsedReleaseEntry] = OrderedDict()
_VERIFIED_RELEASE_CACHE_LOCK = threading.RLock()
_VERIFIED_RELEASE_CACHE_LIMIT = 256
_VERIFIED_RELEASE_CACHE_BYTES = 16 * 1024 * 1024
_OPERATION_VIEW_CACHE: OrderedDict[tuple[str, int, int, int], ApplicationOperation] = OrderedDict()
_OPERATION_VIEW_CACHE_LOCK = threading.RLock()
_OPERATION_VIEW_CACHE_LIMIT = 2048
_OPERATION_VIEW_CACHE_BYTES = 16 * 1024 * 1024


def _key(value: str) -> str:
    token = str(value or "").strip()
    if not token:
        raise ApplicationStoreError("record identity is required")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def application_definition_record_path(state_dir: Path, application_id: str) -> Path:
    """Path of the mutable definition used by the catalog read projection."""
    return Path(state_dir) / "applications" / "definitions" / _key(application_id) / "current.json"


def application_installation_record_path(state_dir: Path, application_id: str) -> Path:
    return Path(state_dir) / "applications" / "installations" / _key(application_id) / "current.json"


def application_release_record_path(state_dir: Path, application_id: str, release_digest: str) -> Path:
    digest = str(release_digest or "").split(":", 1)[-1]
    return Path(state_dir) / "applications" / "releases" / _key(application_id) / f"{digest}.json"


def _read(
    path: Path, *, source_digests: dict[Path, str] | None = None, missing_message: str | None = None,
    source: bytes | None = None,
) -> dict[str, Any]:
    try:
        if source is None and source_digests is None:
            payload = json.loads(path.read_text(encoding="utf-8"))
        else:
            data = path.read_bytes() if source is None else source
            payload = json.loads(data.decode("utf-8"))
            if source_digests is not None:
                source_digests[path] = hashlib.sha256(data).hexdigest()
    except (OSError, json.JSONDecodeError) as exc:
        if missing_message is not None and isinstance(exc, OSError):
            if isinstance(exc, FileNotFoundError) or not path.is_file():
                raise FileNotFoundError(missing_message) from exc
        raise ApplicationStoreError(f"cannot read Application record {path.name}") from exc
    if not isinstance(payload, Mapping):
        raise ApplicationStoreError(f"Application record {path.name} is not an object")
    return dict(payload)


@lru_cache(maxsize=16)
def _application_entrypoint_index(
    definitions: tuple[tuple[Path, int, int, int], ...],
) -> dict[str, tuple[str, ...]]:
    entries: dict[str, set[str]] = {}
    for path, _, _, _ in definitions:
        application = Application.from_mapping(_read(path))
        if path.parent.name != _key(application.application_id):
            raise ApplicationStoreError("Application path identity mismatch")
        for entrypoint in application.entrypoints:
            ref = str(entrypoint.get("presentation_ref") or "")
            if ref:
                entries.setdefault(ref, set()).add(application.application_id)
    return {ref: tuple(sorted(application_ids)) for ref, application_ids in entries.items()}


def _write_derived_sequence_cache(path: Path, sequence: int) -> None:
    """Best-effort cursor for an immutable event directory.

    The numbered audit event is the durable source of truth. Requiring a
    second fsync plus directory sync for this rebuildable cursor doubled the
    latency of every runtime access decision on slow storage. A torn or stale
    cursor is safe: append scans forward under the mutation lock.
    """

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schema": "adaos.application.access_audit_sequence.v1",
                    "sequence": int(sequence),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    except OSError:
        # This cursor is derived from the immutable numbered events.
        return


def _same_restore_outcome(
    existing: Mapping[str, Any], candidate: Mapping[str, Any]
) -> bool:
    """Treat a repeated verified restore as the same immutable outcome.

    Application updates can fail before activation and retry against the same
    content-addressed snapshot.  Restoring it again is safe, but the executor
    observes a new wall-clock ``restored_at`` value.  The receipt identity is
    deliberately the snapshot reference, so time is evidence metadata rather
    than part of that identity.  All other fields remain fail-closed.
    """

    if (
        existing.get("schema") != "adaos.application.data_restore.v1"
        or candidate.get("schema") != "adaos.application.data_restore.v1"
        or existing.get("status") != "restored"
        or candidate.get("status") != "restored"
    ):
        return False
    ignored = {"restored_at"}
    return {
        key: value for key, value in existing.items() if key not in ignored
    } == {key: value for key, value in candidate.items() if key not in ignored}


def _encode_event_cursor(sequence: int) -> str:
    raw = json.dumps({"after": int(sequence)}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_event_cursor(cursor: str | None) -> int:
    if cursor is None:
        return 0
    try:
        token = str(cursor).strip()
        payload = json.loads(
            base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8")
        )
    except Exception as exc:
        raise ApplicationStoreError("invalid Application operation event cursor") from exc
    if not isinstance(payload, Mapping) or set(payload) != {"after"}:
        raise ApplicationStoreError("invalid Application operation event cursor")
    sequence = payload.get("after")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
        raise ApplicationStoreError("invalid Application operation event cursor")
    return sequence


@dataclass(slots=True)
class NavigationSourceObservation:
    definition_digests: dict[Path, str] = field(default_factory=dict)
    installation_digests: dict[Path, str] = field(default_factory=dict)
    grant_digests: dict[Path, str] = field(default_factory=dict)
    channel_set_digests: dict[Path, str] = field(default_factory=dict)
    runtime_channel_digests: dict[str, str] = field(default_factory=dict)
    non_definition_digest: str | None = None


@dataclass(slots=True)
class NavigationOwnerSources:
    installations: dict[str, InstallationProjectionRecord]
    grants: dict[str, GrantReferenceSource]
    digests: dict[Path, str]
    reused_installations: set[str]
    reused_grants: set[str]


class ApplicationStore:
    """Durable local Application aggregate state.

    Immutable package bytes and legacy ProjectRelease plans remain in Artifact
    Pipeline stores. This store owns only product identity, compatibility
    envelopes, selections, subscriptions, grants, and operation receipts.
    """

    def __init__(self, state_dir: Path) -> None:
        # ``state_dir`` comes from AgentPaths, not user input. Resolving every
        # short-lived store performs a synchronous filesystem walk and made a
        # burst of first-paint reads serialize for seconds on Windows.
        self.state_dir = Path(os.path.abspath(os.fspath(Path(state_dir).expanduser())))
        self._records_dir = self.state_dir / "applications"

    @property
    def root(self) -> Path:
        self._records_dir.mkdir(parents=True, exist_ok=True)
        return self._records_dir

    @property
    def lock_path(self) -> Path:
        return self.root / ".mutation.lock"

    def _current_path(self, collection: str, identity: str) -> Path:
        # Record writers create their parents when they commit. Exact reads
        # can address a missing or existing record without creating a directory.
        return self._records_dir / collection / _key(identity) / "current.json"

    def _list_current(self, collection: str, loader: Callable[[Mapping[str, Any]], _T], *,
                      source_digests: dict[Path, str] | None = None) -> tuple[_T, ...]:
        parent = self.root / collection
        if not parent.is_dir():
            return ()
        values = [loader(_read(path, source_digests=source_digests)) for path in parent.glob("*/current.json")]
        return tuple(values)

    def get_application(self, application_id: str) -> Application:
        path = self._current_path("definitions", application_id)
        value = Application.from_mapping(_read(path, missing_message=f"Application not found: {application_id}"))
        if value.application_id != application_id:
            raise ApplicationStoreError("Application path identity mismatch")
        return value

    def list_applications(self) -> tuple[Application, ...]:
        applications = []
        for path in (self.root / "definitions").glob("*/current.json"):
            application = Application.from_mapping(_read(path))
            if path.parent.name != _key(application.application_id):
                raise ApplicationStoreError("Application path identity mismatch")
            applications.append(application)
        return tuple(sorted(applications, key=lambda item: item.application_id))

    @observe_read("application_registry.catalog_definitions")
    def observe_catalog_definitions(self) -> tuple[Application, ...]:
        """Verify native definitions for one prepared catalog membership."""
        from .registry_navigation import NavigationProjectionUnavailable

        navigation = self._navigation_projection()
        for _attempt in range(2):
            cut = navigation.lifecycle_definition_view()
            if cut is None:
                raise NavigationProjectionUnavailable("catalog_definition_projection_unprepared")
            failure = None
            definitions: tuple[Application, ...] = ()
            try:
                definitions = tuple(self.get_application(fact.application_id) for fact in cut.facts)
            except (OSError, ApplicationStoreError, TypeError, ValueError) as exc:
                failure = exc
            latest = navigation.lifecycle_definition_view(cut)
            if latest is None:
                raise NavigationProjectionUnavailable("catalog_definition_projection_unprepared")
            if latest.facts != cut.facts:
                continue
            if failure is not None:
                raise NavigationProjectionUnavailable("catalog_definition_source_unavailable") from failure
            if any(
                (value.revision, value.publisher_ref, value.publisher)
                != (fact.revision, fact.publisher_ref, fact.publisher)
                for value, fact in zip(definitions, cut.facts, strict=True)
            ):
                raise NavigationProjectionUnavailable("catalog_definition_source_changed")
            return definitions
        raise NavigationProjectionUnavailable("catalog_definition_membership_changed")

    def application_definitions_for_identities(self, tokens: Iterable[str]) -> tuple[Application, ...]:
        """Hydrate only the current definitions matching the supplied identities."""
        from .registry_navigation import NavigationProjectionUnavailable

        wanted = tuple(sorted(set(tokens)))
        if not wanted:
            return ()
        navigation = self._navigation_projection()
        candidates = navigation.definition_identity_candidates(wanted)
        if candidates is None:
            raise NavigationProjectionUnavailable("definition_identity_profile_unprepared")
        applications = []
        for application_id, expected in candidates:
            try:
                definition = self.get_application(application_id)
                projected = json.loads(expected)
            except (OSError, ValueError, TypeError) as exc:
                raise NavigationProjectionUnavailable("definition_identity_source_unavailable") from exc
            if definition.to_dict() != projected:
                raise NavigationProjectionUnavailable("definition_identity_source_changed")
            applications.append(definition)
        if navigation.definition_identity_candidates(wanted) != candidates:
            raise NavigationProjectionUnavailable("definition_identity_membership_changed")
        return tuple(applications)

    def publisher_application_page(
        self, publisher_ref: str, *, offset: int, limit: int | None,
    ) -> tuple[Application, ...] | None:
        """Verify current publisher membership against its owning definitions."""
        from .registry_navigation import NavigationProjectionUnavailable

        navigation = self._navigation_projection()
        candidates = navigation.publisher_definition_page(publisher_ref, offset=offset, limit=limit)
        if candidates is None:
            return None
        applications = []
        for candidate in candidates:
            try:
                application = self.get_application(candidate.application_id)
            except (OSError, RuntimeError, ValueError) as exc:
                raise NavigationProjectionUnavailable("publisher_definition_page_changed") from exc
            if (application.publisher_ref != publisher_ref or application.revision != candidate.revision
                    or application.updated_at != candidate.updated_at
                    or application.legacy_project_id != candidate.legacy_project_id
                    or (application.display.get("title") or application.application_id) != candidate.title):
                raise NavigationProjectionUnavailable("publisher_definition_page_changed")
            applications.append(application)
        if navigation.publisher_definition_page(publisher_ref, offset=offset, limit=limit) != candidates:
            raise NavigationProjectionUnavailable("publisher_definition_page_changed")
        return tuple(applications)

    def _current_definition_paths(self) -> Iterator[Path]:
        try:
            entries = os.scandir(self.root / "definitions")
        except FileNotFoundError:
            return
        with entries:
            for entry in entries:
                if entry.is_dir():
                    yield Path(entry.path) / "current.json"

    def read_navigation_definitions(
        self, *, prepared: Mapping[Path, tuple[str, dict[str, Any]]], preferred_applications: Iterable[str],
        check_cancelled: Callable[[], None], observed_digests: Mapping[Path, str] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[Path, str], set[str]]:
        """Read definitions using digest observations made under the same owner lock."""
        digests: dict[Path, str] = {}
        definitions: dict[str, dict[str, Any]] = {}
        reused: set[str] = set()
        paths = list(self._current_definition_paths() if observed_digests is None else observed_digests)
        preferred_paths = {self._current_path("definitions", app_id) for app_id in preferred_applications}
        paths.sort(key=lambda path: path not in preferred_paths)

        def observe_source(path: Path) -> tuple[str | None, bytes | None]:
            digest = observed_digests.get(path) if observed_digests is not None else None
            previous = prepared.get(path)
            if previous is not None and previous[0] == digest:
                return digest, None
            try:
                content = path.read_bytes()
            except FileNotFoundError:
                # A directory can retain older records without a current definition.
                return None, None
            except OSError as exc:
                raise ApplicationStoreError(f"cannot read Application record {path.name}") from exc
            return hashlib.sha256(content).hexdigest(), content

        def source_observations():
            if os.name != "nt" or len(paths) < 128 or observed_digests is not None:
                for path in paths:
                    check_cancelled()
                    yield path, observe_source(path)
                return
            # Keep reads inside this reconciliation's source lock and bound the
            # outstanding work. Only the owner thread validates and commits rows.
            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="application-definition") as pool:
                for start in range(0, len(paths), 16):
                    check_cancelled()
                    batch = paths[start:start + 16]
                    yield from zip(batch, pool.map(observe_source, batch), strict=True)

        for path, (digest, content) in source_observations():
            check_cancelled()
            if digest is None:
                continue
            previous = prepared.get(path)
            if previous is not None and previous[0] == digest:
                payload = previous[1]
                reused.add(payload["application_id"])
            else:
                assert content is not None
                try:
                    raw = json.loads(content.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ApplicationStoreError(f"cannot read Application record {path.name}") from exc
                if not isinstance(raw, Mapping):
                    raise ApplicationStoreError(f"Application record {path.name} is not an object")
                payload = Application.from_mapping(raw).to_dict()
            application_id = payload["application_id"]
            if os.path.normcase(path.parent.name) != os.path.normcase(_key(application_id)):
                raise ApplicationStoreError("Application path identity mismatch")
            digests[path] = digest
            definitions[application_id] = payload
        return dict(sorted(definitions.items())), digests, reused

    def read_navigation_installations_and_grants(
        self, *, prepared_installations: Mapping[Path, tuple[str, InstallationProjectionRecord]] | None = None,
        observed_installations: Mapping[Path, str] | None = None,
        prepared_grants: Iterable[GrantReferenceSource] = (),
        observed_grants: Mapping[Path, str] | None = None, check_cancelled: Callable[[], None] = lambda: None,
    ) -> NavigationOwnerSources:
        """Use the bytes parsed for reconciliation as the same owner witness."""
        from .registry_grants import GrantReferenceSource

        digests: dict[Path, str] = {}
        installations = {}
        reused_installations = set()
        prepared_installations = prepared_installations or {}
        paths = (list(observed_installations) if observed_installations is not None
                 else (self.root / "installations").glob("*/current.json"))
        observed_installations = observed_installations or {}
        for path in paths:
            check_cancelled()
            previous = prepared_installations.get(path)
            digest = observed_installations.get(path)
            content = None
            if previous is None or digest != previous[0]:
                try:
                    content = path.read_bytes()
                except OSError as exc:
                    raise ApplicationStoreError("cannot read Application installation record") from exc
                digest = hashlib.sha256(content).hexdigest()
            if previous is not None and digest == previous[0]:
                record = previous[1]
                reused_installations.add(record.application_id)
            else:
                assert content is not None
                value = ApplicationInstallation.from_mapping(_read(path, source=content))
                if application_installation_record_path(self.state_dir, value.application_id) != path:
                    raise ApplicationStoreError("ApplicationInstallation path identity mismatch")
                record = InstallationProjectionRecord.from_installation(value, "sha256:" + digest)
            digests[path] = digest
            installations[record.application_id] = record
        prepared = {self._current_path("application_access_grants", source.reference.grant_id): source
                    for source in prepared_grants}
        observed = observed_grants or {}
        grants = {}
        reused = set()
        for path in (self.root / "application_access_grants").glob("*/current.json"):
            check_cancelled()
            previous = prepared.get(path)
            digest = observed.get(path)
            if previous is not None and digest is not None and previous.matches("sha256:" + digest):
                source = previous
                reused.add(source.reference.grant_id)
            else:
                try:
                    content = path.read_bytes()
                except OSError as exc:
                    raise ApplicationStoreError("cannot read Application grant record") from exc
                digest = hashlib.sha256(content).hexdigest()
                if previous is not None and previous.matches("sha256:" + digest):
                    source = previous
                    reused.add(source.reference.grant_id)
                else:
                    value = ApplicationAccessGrant.from_mapping(_read(path, source=content))
                    if self._current_path("application_access_grants", value.grant_id) != path:
                        raise ApplicationStoreError("ApplicationAccessGrant path identity mismatch")
                    source = GrantReferenceSource.observe(value, "sha256:" + digest)
            digests[path] = digest
            grants[source.reference.grant_id] = source
        return NavigationOwnerSources(installations, grants, digests, reused_installations, reused)

    def navigation_source_digest(
        self, release_refs: Iterable[tuple[str, str]], *,
        definition_digests: Mapping[Path, str] | None = None,
        owner_record_digests: Mapping[Path, str] | None = None,
        release_record_digests: Mapping[tuple[str, str], str] | None = None,
        runtime_channel_digests: Mapping[str, str] | None = None,
        observation: NavigationSourceObservation | None = None,
    ) -> str | None:
        """Fingerprint the exact sources of a prepared navigation generation."""
        root = self.root
        channel_root = root / "runtime_channels"
        installation_root = root / "installations"
        grant_root = root / "application_access_grants"
        channel_set_root = root / "channels"

        def channel_files() -> frozenset[Path] | None:
            try:
                with os.scandir(channel_root) as entries:
                    names = {os.path.normcase(entry.name): entry.name for entry in entries}
            except FileNotFoundError:
                return frozenset()
            except OSError:
                return None
            native = [name for name in names if name.endswith(".sqlite3")]
            if any(name + suffix in names for name in native for suffix in ("-wal", "-journal")):
                return None
            return frozenset(channel_root / names[name] for name in native)

        channels = channel_files()
        if channels is None:
            return None
        collections = ("runtime_selections",)
        if owner_record_digests is None:
            collections = ("installations", "application_access_grants", *collections)
        if definition_digests is None:
            definition_digests = {}
            try:
                for path in self._current_definition_paths():
                    try:
                        with path.open("rb") as source:
                            definition_digests[path] = hashlib.file_digest(source, "sha256").hexdigest()
                    except FileNotFoundError:
                        # History can outlive the current definition.
                        continue
            except OSError:
                return None
        paths = [path for collection in collections
                 for path in (root / collection).glob("*/current.json")]
        paths.extend(channel_set_root.glob("*.json"))
        paths.extend(channels)
        releases = {self._release_path(app_id, digest): (app_id, digest) for app_id, digest in release_refs}
        known_digests = {**definition_digests, **(owner_record_digests or {})}
        if runtime_channel_digests:
            current_channels = {channel_root / f"{key}.sqlite3": digest for key, digest in runtime_channel_digests.items()}
            if not current_channels.keys() <= channels:
                return None
            known_digests.update(current_channels)
        if release_record_digests:
            known_digests.update({path: release_record_digests[ref].removeprefix("sha256:")
                                  for path, ref in releases.items() if ref in release_record_digests})
        contents = []
        observed_definitions = {}
        observed_installations = {}
        observed_grants = {}
        observed_channel_sets = {}
        observed_runtime_channels = {}
        non_definition_contents = []
        try:
            for path in sorted(set(paths) | releases.keys() | known_digests.keys()):
                digest = known_digests.get(path)
                if digest is None:
                    try:
                        with path.open("rb") as source:
                            digest = hashlib.file_digest(source, "sha256").hexdigest()
                    except FileNotFoundError:
                        if path not in releases:
                            return None
                        digest = None
                item = (path.relative_to(root).as_posix(), digest)
                contents.append(item)
                if observation is not None:
                    if path in definition_digests:
                        observed_definitions[path] = digest
                    else:
                        non_definition_contents.append(item)
                        if path.parent.parent == installation_root and digest is not None:
                            observed_installations[path] = digest
                        elif path.parent.parent == grant_root and digest is not None:
                            observed_grants[path] = digest
                        elif path.parent == channel_set_root and digest is not None:
                            observed_channel_sets[path] = digest
                        elif path in channels and digest is not None:
                            observed_runtime_channels[path.stem] = digest
        except OSError:
            return None
        if channel_files() != channels:
            return None
        if observation is not None:
            observation.definition_digests = observed_definitions
            observation.installation_digests = observed_installations
            observation.grant_digests = observed_grants
            observation.channel_set_digests = observed_channel_sets
            observation.runtime_channel_digests = observed_runtime_channels
            observation.non_definition_digest = hashlib.sha256(
                json.dumps(non_definition_contents, separators=(",", ":")).encode(),
            ).hexdigest()
        return hashlib.sha256(json.dumps(contents, separators=(",", ":")).encode()).hexdigest()

    def _navigation_projection(self):
        from adaos.services.application_registry_projection import ApplicationRegistryProjection

        return ApplicationRegistryProjection(self.state_dir).navigation

    def _persist_definition(self, value: Application) -> None:
        """The caller owns the Application mutation lock."""
        projection = self._navigation_projection()
        intent = projection.begin_definition(value.application_id, value)
        path = application_definition_record_path(self.state_dir, value.application_id)
        digest = atomic_write_json(path, value.to_dict(), content_digest=True)
        if digest is None:
            raise ApplicationStoreError("Application definition source digest was not recorded")
        projection.finish_definition(intent, value, digest)

    def application_ids_for_entrypoint(self, presentation_ref: str) -> tuple[str, ...]:
        """Find candidate Applications from definitions, independently of live channels."""
        projected = self._navigation_projection().lookup(presentation_ref, runtime=False)
        if projected is not None:
            return projected
        # Compatibility only for a not-yet-prepared profile (old/runtime
        # startup/standalone store). A dirty current projection never falls
        # through to an unrelated definition scan.
        return self._entrypoint_compatibility_lookup(
            presentation_ref,
            (self.root / "definitions").glob("*/current.json"),
            source="definition_candidates",
        )

    def list_source_applications(
        self, source_kind: str, source_id: str, *, require_addressed: bool = False,
    ) -> tuple[Application, ...]:
        """Resolve authoring ownership from the existing definition/delivery relations.

        A Project association, a presentation declaration and exact owned
        release membership are distinct facts. Delivery includes shared
        dependencies and is only a candidate relation. Verify matching
        authorities and recheck the relevant relation before returning;
        neither a dirty projection nor an unresolved edition proves absence.
        Unprepared standalone/migration stores retain explicit compatibility.
        """
        from .registry_navigation import NavigationProjectionUnavailable

        if source_kind not in {"project", "skill", "scenario"} or not isinstance(source_id, str) or not source_id:
            raise ValueError("An explicit authoring source kind/id is required")
        navigation = self._navigation_projection()
        ref = f"{source_kind}:{source_id}"
        if source_kind == "project":
            candidates = navigation.definition_ids(legacy_project_id=source_id)
        else:
            candidates = navigation.lookup(ref, runtime=False)
        if candidates is None:
            if require_addressed:
                raise NavigationProjectionUnavailable("source_profile_unprepared")
            return self._list_source_applications_compatibility(source_kind, source_id)

        if source_kind == "project":
            try:
                values = tuple(self.get_application(identity) for identity in candidates)
            except (OSError, RuntimeError, ValueError) as exc:
                raise NavigationProjectionUnavailable("source_definition_authority_changed") from exc
            if (any(item.legacy_project_id != source_id for item in values)
                    or navigation.definition_ids(legacy_project_id=source_id) != candidates):
                raise NavigationProjectionUnavailable("source_definition_authority_changed")
            return values

        delivery = navigation.delivery_candidates(ref)
        if delivery is None:
            raise NavigationProjectionUnavailable("source_delivery_projection_changed")
        definitions = set(candidates)
        authorities = {item.application_id: item for item in delivery.authorities}
        matches = []
        try:
            for application_id in sorted(definitions | authorities.keys()):
                app = self.get_application(application_id)
                declared = any(entry.get("presentation_ref") == ref for entry in app.entrypoints)
                if declared != (application_id in definitions):
                    raise NavigationProjectionUnavailable("source_definition_authority_changed")
                if declared or self._delivery_authority_owns_source(authorities[application_id], ref):
                    matches.append(app)
        except NavigationProjectionUnavailable:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise NavigationProjectionUnavailable("source_delivery_authority_changed") from exc
        if (navigation.lookup(ref, runtime=False) != candidates
                or navigation.delivery_candidates(ref) != delivery):
            raise NavigationProjectionUnavailable("source_delivery_projection_changed")
        return tuple(matches)

    def _delivery_authority_owns_source(self, candidate, ref: str) -> bool:
        """Check one exact selected/installed witness and its owned members."""
        from .registry_navigation import NavigationProjectionUnavailable

        app_id = candidate.application_id
        try:
            baseline = self.get_installation(app_id)
        except FileNotFoundError:
            baseline = None
        installed = (
            (baseline.installed_release_digest, baseline.revision, baseline.status)
            if baseline is not None else (None, None, None)
        )
        if installed != (candidate.installed_digest, candidate.installation_revision, candidate.installation_status):
            raise NavigationProjectionUnavailable("source_installation_authority_changed")
        snapshot = self.read_application_runtime_channel(app_id, require_addressed=True)
        edition = snapshot.selected_edition
        selected_digest = edition.release_digest if edition is not None else None
        selection_digest = snapshot.observation_digest() if edition is not None else None
        if (selected_digest, selection_digest) != (candidate.selected_digest, candidate.selection_digest):
            raise NavigationProjectionUnavailable("source_selection_authority_changed")
        releases = {selected_digest} if selected_digest else set()
        if baseline is not None and baseline.status == "active":
            releases.add(baseline.installed_release_digest)
        return any(self.release_owns_source(app_id, release_digest, ref) for release_digest in sorted(releases))

    def _list_source_applications_compatibility(self, source_kind: str, source_id: str) -> tuple[Application, ...]:
        from .registry_navigation import record_application_inventory_fallback

        record_application_inventory_fallback(self.state_dir, "authoring_source")
        if source_kind == "project":
            return tuple(item for item in self.list_applications() if item.legacy_project_id == source_id)
        ref = f"{source_kind}:{source_id}"
        releases: dict[str, set[str]] = {}
        snapshots, _ = self.runtime_channel_catalog_snapshot(include_pending=False)
        for snapshot in snapshots:
            if snapshot.selected_edition is not None:
                releases.setdefault(snapshot.application_id, set()).add(snapshot.selected_edition.release_digest)
        for item in self.list_installations():
            if item.status == "active":
                releases.setdefault(item.application_id, set()).add(item.installed_release_digest)
        return tuple(app for app in self.list_applications() if (
            any(entry.get("presentation_ref") == ref for entry in app.entrypoints)
            or any(self.release_owns_source(app.application_id, release_digest, ref)
                   for release_digest in sorted(releases.get(app.application_id, ())))
        ))

    def runtime_application_ids_for_entrypoint(self, presentation_ref: str, *, require_addressed: bool = False) -> tuple[str, ...]:
        """Find candidate owners with a channel or legacy runtime selection.

        Channel filenames and definition directories use the same identity
        hash. Look at those definitions, not every historical/uninstalled
        Application, and do not open unrelated SQLite channels just to find
        an entrypoint. The caller must still read the matching channel and
        verify exact release membership and admission.
        """
        from .registry_navigation import NavigationProjectionUnavailable
        from .runtime_channel import RuntimeChannelConflict

        try:
            projected = self._navigation_projection().lookup(presentation_ref, runtime=True)
        except NavigationProjectionUnavailable as exc:
            raise RuntimeChannelConflict(str(exc)) from exc
        if projected is not None:
            return projected
        if require_addressed:
            raise RuntimeChannelConflict("Application entrypoint projection is not prepared")
        fallback_started = time.perf_counter()
        root = self.root
        keys = {path.stem for path in (root / "runtime_channels").glob("*.sqlite3")}
        keys.update(
            _key(selection.application_id)
            for selection in self._list_current("runtime_selections", RuntimeSelection.from_mapping)
        )
        return self._entrypoint_compatibility_lookup(
            presentation_ref,
            (root / "definitions" / key / "current.json" for key in keys),
            source="runtime_candidates",
            started_at=fallback_started,
        )

    def _entrypoint_compatibility_lookup(
        self, presentation_ref: str, paths: Iterable[Path], *, source: str,
        started_at: float | None = None,
    ) -> tuple[str, ...]:
        """Measure the legacy path used only before profile readiness."""
        from .registry_navigation import record_application_inventory_fallback

        record_application_inventory_fallback(self.state_dir, source)
        started = started_at if started_at is not None else time.perf_counter()
        candidates = tuple(paths)
        result = self._entrypoint_index_for_paths(presentation_ref, candidates)
        duration_ms = (time.perf_counter() - started) * 1000.0
        if duration_ms >= _SLOW_ENTRYPOINT_COMPATIBILITY_SCAN_MS:
            _log.warning(
                "application entrypoint compatibility scan slow source=%s "
                "candidate_paths=%d duration_ms=%.3f",
                source,
                len(candidates),
                duration_ms,
            )
        return result

    @staticmethod
    def _entrypoint_index_for_paths(
        presentation_ref: str, paths: Iterable[Path],
    ) -> tuple[str, ...]:
        definitions = []
        for path in sorted(paths):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            definitions.append((path, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size))
        return _application_entrypoint_index(tuple(definitions)).get(presentation_ref, ())

    def list_managed_applications(
        self, owner_application_id: str, *, authority_only: bool = False
    ) -> tuple[Application, ...]:
        owner_id = str(owner_application_id or "").strip().lower()
        if not owner_id:
            return ()
        if not authority_only:
            identities = self._navigation_projection().definition_ids(owner_application_id=owner_id)
            if identities is not None:
                values = tuple(self.get_application(identity) for identity in identities)
                if any(item.kind != "project" or item.owner_application_id != owner_id for item in values):
                    raise ApplicationStoreError("managed Application relation changed during lookup")
                return values
        return tuple(
            item
            for item in self.list_applications()
            if item.kind == "project"
            and item.owner_application_id == owner_id
        )

    def _project_already_mapped(self, value: Application) -> bool:
        """Check the existing Project relation under the Application mutation lock."""
        from .registry_navigation import NavigationProjectionUnavailable

        try:
            candidates = self._navigation_projection().definition_ids(legacy_project_id=value.legacy_project_id)
        except NavigationProjectionUnavailable:
            candidates = None
        if candidates is not None:
            others = tuple(identity for identity in candidates if identity != value.application_id)
            if not others:
                return False
            try:
                if any(self.get_application(identity).legacy_project_id == value.legacy_project_id for identity in others):
                    return True
            except FileNotFoundError:
                pass

        # A standalone, pending or inconsistent projection needs a native
        # check. The same mutation lock also protects that recovery path.
        return any(item.legacy_project_id == value.legacy_project_id and item.application_id != value.application_id
                   for item in self.list_applications())

    def _validate_application_relationships(self, value: Application) -> None:
        if value.kind == "project":
            try:
                owner = self.get_application(str(value.owner_application_id))
            except FileNotFoundError as exc:
                raise ApplicationStoreError(
                    "managed Project owner Application is not registered"
                ) from exc
            if owner.kind != "application":
                raise ApplicationStoreError(
                    "managed Project owner must be an ordinary Application"
                )
            if owner.publisher_ref != value.publisher_ref:
                raise ApplicationStoreError(
                    "managed Project and owner must have the same publisher"
                )
            if owner.lifecycle != "active":
                raise ApplicationStoreError(
                    "managed Project owner Application must be active"
                )
        elif value.lifecycle != "active" and self.list_managed_applications(
            value.application_id, authority_only=True
        ):
            raise ApplicationStoreError(
                "Application with managed Projects cannot be retired or archived"
            )

    def save_application(self, value: Application, *, expected_revision: int) -> Application:
        with mutation_lock(self.lock_path, timeout_s=30.0):
            try:
                current = self.get_application(value.application_id)
            except FileNotFoundError:
                current = None
            observed = current.revision if current is not None else 0
            if expected_revision != observed:
                raise ApplicationRevisionConflict(expected=expected_revision, observed=observed)
            if value.revision != observed + 1:
                raise ApplicationStoreError("Application revision must advance by exactly one")
            if current is not None and current.legacy_project_id != value.legacy_project_id:
                raise ApplicationStoreError("legacy Project identity is immutable")
            if current is not None and (
                current.kind != value.kind
                or current.owner_application_id != value.owner_application_id
            ):
                raise ApplicationStoreError(
                    "Application kind and owner relationship are immutable"
                )
            self._validate_application_relationships(value)
            if self._project_already_mapped(value):
                raise ApplicationStoreError("legacy Project is already mapped to another Application")
            self._persist_definition(value)
            return value

    def delete_unpublished_application(
        self,
        application_id: str,
        *,
        expected_revision: int,
    ) -> dict[str, Any]:
        """Delete one exact local-only Application definition.

        Published, installed, subscribed, selected, or access-bearing Applications
        are lifecycle records rather than disposable development state.  Refuse
        deletion whenever any of those durable references exist.
        """

        with mutation_lock(self.lock_path, timeout_s=30.0):
            application = self.get_application(application_id)
            if application.revision != expected_revision:
                raise ApplicationRevisionConflict(
                    expected=expected_revision,
                    observed=application.revision,
                )
            if self.list_releases(application_id):
                raise ApplicationStoreError(
                    "published Application releases cannot be deleted as local development"
                )
            managed = self.list_managed_applications(application_id, authority_only=True)
            if managed:
                raise ApplicationStoreError(
                    "Application with managed Projects cannot be deleted"
                )
            channels_path = self._channel_path(application_id)
            if channels_path.is_file() and (self.get_channels(application_id).get("channels") or {}):
                raise ApplicationStoreError(
                    "published Application channels cannot be deleted as local development"
                )
            from .runtime_channel import ApplicationRuntimeChannel

            referenced = (
                any(item.application_id == application_id for item in self.list_installations())
                or any(item.application_id == application_id for item in self.list_subscriptions())
                or self.read_application_runtime_channel(application_id, authority_only=True).selected_edition is not None
                or bool(ApplicationRuntimeChannel(self.state_dir, application_id).pending_transitions())
                or bool(self.list_grants(application_id))
                # Deletion depends on authoritative absence of native grants.
                or any(item.application_id == application_id for item in self.list_application_access_grants())
            )
            if referenced:
                raise ApplicationStoreError(
                    "installed, selected, subscribed, or access-bearing Application cannot be deleted"
                )
            path = self._current_path("definitions", application_id)
            projection = self._navigation_projection()
            intent = projection.begin_definition(application_id, None)
            path.unlink()
            try:
                path.parent.rmdir()
            except OSError:
                pass
            if channels_path.is_file():
                channels_path.unlink()
            projection.finish_definition(intent, None)
            return {
                "ok": True,
                "application_id": application_id,
                "revision": application.revision,
                "definition_removed": True,
            }

    def _release_path(self, application_id: str, release_digest: str) -> Path:
        return application_release_record_path(self.state_dir, application_id, release_digest)

    def _persist_release_interface(self, value: ApplicationRelease, payload: Mapping[str, Any], *,
                                   existing_source_digest: str | None = None) -> bool:
        """Prepare immutable declarations at the release owner boundary.

        Replaying the same immutable release also repairs an interrupted
        projection; it does not construct a second release or grant.
        """
        from .release_interface import prepare_release_interface
        from adaos.domain.application_access import canonical_payload_digest

        projection = self._navigation_projection()
        if existing_source_digest is not None:
            # The caller already validated the exact persisted immutable
            # release. An identical prepared interface requires no new
            # intent or compiler run; a pending/missing one is repaired.
            if projection.prepared_release_access_declarations(value.application_id, value.release_digest,
                    source_bytes_digest=existing_source_digest, source_record_digest=canonical_payload_digest(payload),
                    require_ready=False) is not None:
                return False
        descriptor = prepare_release_interface(value)
        intent = projection.begin_release(descriptor)
        source_digest = existing_source_digest
        if source_digest is None:
            source_digest = atomic_write_json(self._release_path(value.application_id, value.release_digest),
                                              payload, content_digest=True)
        if source_digest is None:
            raise ApplicationStoreError("Application release source digest was not recorded")
        return projection.finish_release(intent, descriptor, release=value, source_bytes_digest=source_digest)

    def _prepare_release_tool_interfaces(self, release: ApplicationRelease, *, repair: bool = False) -> None:
        from adaos.domain.artifact_release import ArtifactPackageRef
        from adaos.services.artifact_pipeline.packages import (
            ContentAddressedPackageStore, PackageVerificationError, verify_artifact_package,
        )
        from .registry_navigation import NavigationProjectionUnavailable
        from .release_tool_interfaces import prepare_skill_package_interface

        project = release.project_release
        components = tuple((package.digest, package) for package in project.components if package.kind == "skill")
        dependencies = tuple((package.package_digest, package) for package in project.resolved_dependencies
                             if package.kind == "skill")
        packages = (*components, *dependencies)
        if not packages:
            return
        archive_store = ContentAddressedPackageStore(self.state_dir / "artifact_pipeline" / "packages")
        projection = self._navigation_projection()
        try:
            existing = frozenset() if repair else projection.prepared_skill_package_digests(tuple(digest for digest, _ in packages))
        except NavigationProjectionUnavailable:
            existing = frozenset()
        interfaces = []
        for digest, package in packages:
            if digest in existing:
                continue
            try:
                with archive_store.package_path(digest).open("rb") as source:
                    archive = source.read(archive_store.limits.max_archive_bytes + 1)
                verified = verify_artifact_package(
                    archive, expected_digest=digest, limits=archive_store.limits, include_skill_tool_manifest=True,
                )
            except FileNotFoundError:
                continue
            except (OSError, PackageVerificationError, ValueError) as exc:
                _log.info("Skill package interface unavailable package=%s error_type=%s", digest, type(exc).__name__)
                continue
            if isinstance(package, ArtifactPackageRef) and verified.ref != package:
                continue
            if (verified.ref.key == package.key and verified.ref.version == package.version
                    and (interface := prepare_skill_package_interface(verified)) is not None):
                interfaces.append(interface)
        try:
            projection.put_skill_package_interfaces(interfaces)
        except (OSError, NavigationProjectionUnavailable) as exc:
            # A completed release retains its authority if the derived view
            # needs targeted repair. The exact ABI read reports unavailable.
            _log.warning("Application tool interface projection unavailable application=%s error_type=%s",
                         release.application_id, type(exc).__name__)

    def _require_release_owner(self, value: ApplicationRelease) -> None:
        application = self.get_application(value.application_id)
        if application.publisher_ref != value.publisher_ref:
            raise ApplicationStoreError("ApplicationRelease publisher does not own Application")
        if application.legacy_project_id != value.project_release.project_id:
            raise ApplicationStoreError("ApplicationRelease belongs to a different legacy Project")

    def recover_release_projection(self, target: ApplicationReleaseExpectation) -> bool:
        """Restore the prepared view from one existing verified release."""
        with mutation_lock(self.lock_path, timeout_s=30.0):
            projection = self._navigation_projection()
            app_id, requested = target.application_id, target.release_digest
            validation = projection.release_validation_source(app_id, requested)
            try:
                path, content, key = self._release_record_bytes(app_id, requested)
            except FileNotFoundError:
                projection.record_rejected_source(validation, None)
                raise
            digest = "sha256:" + key[1].hex()
            try:
                release = self._parse_release_record(app_id, requested, path, content, key)
                self._require_release_owner(release)
            except (ApplicationStoreError, ValueError):
                projection.record_rejected_source(validation, digest)
                raise
            changed = self._persist_release_interface(release, release.to_dict(), existing_source_digest=digest)
            if not changed:
                changed = projection.retain_verified_release_validation(app_id, requested, digest)
        self._prepare_release_tool_interfaces(release, repair=True)
        return changed

    def inspect_release_validation(self, target: ApplicationReleaseExpectation) -> dict[str, Any]:
        """Compare a current immutable source with its private retained validation."""
        from .registry_navigation import NavigationProjectionUnavailable

        app_id, requested = target.application_id, target.release_digest
        source: dict[str, Any]
        verified_digest = None
        try:
            path, content, key = self._release_record_bytes(app_id, requested)
        except FileNotFoundError:
            source = {"status": "missing", "reason": "application_release_source_unavailable"}
        except ApplicationStoreError:
            source = {"status": "unavailable", "reason": "application_release_source_unavailable"}
        else:
            digest = "sha256:" + key[1].hex()
            source = {"content_digest": digest}
            try:
                release = self._parse_release_record(app_id, requested, path, content, key)
                self._require_release_owner(release)
            except FileNotFoundError:
                source.update(status="unavailable", reason="application_release_owner_unavailable")
            except (ApplicationStoreError, ValueError):
                source.update(status="invalid", reason="application_release_source_invalid")
            else:
                verified_digest = digest
                source.update(status="valid", permission_profile_digest=release.permission_profile_digest)
        try:
            navigation = self._navigation_projection()
            validation = navigation.release_validation_source(app_id, requested)
            projection = navigation.observe_source_validation(validation, verified_digest)
        except NavigationProjectionUnavailable as exc:
            projection = {"status": "unavailable", "reason": exc.reason_code}
        return {"schema": "adaos.application.registry_release_source_diagnostics.v1",
                "application_id": app_id, "release_digest": requested, "source": source, "projection": projection}

    @staticmethod
    def observe_current_record(
        application_id: str, fact: ApplicationRecordFact, validation: NativeSourceValidation,
    ) -> tuple[dict[str, Any], Application | ApplicationInstallation | None]:
        missing_reason = f"application_{fact}_source_unavailable"
        try:
            content = validation.path.read_bytes()
        except FileNotFoundError:
            return {"status": "missing", "reason": missing_reason}, None
        except OSError:
            return {"status": "unavailable", "reason": missing_reason}, None
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        loader = Application.from_mapping if fact == ApplicationRecordFact.DEFINITION else ApplicationInstallation.from_mapping
        try:
            value = loader(json.loads(content.decode("utf-8")))
        except (TypeError, ValueError):
            value = None
        if value is None or value.application_id != application_id:
            return {"status": "invalid", "reason": f"application_{fact}_source_invalid", "content_digest": digest}, None
        return {"status": "valid", "content_digest": digest, "revision": value.revision}, value

    def inspect_current_record_validation(self, application_id: str, fact: ApplicationRecordFact) -> dict[str, Any]:
        from .registry_navigation import NavigationProjectionUnavailable

        navigation = self._navigation_projection()
        validation = navigation.current_record_validation_source(application_id, fact)
        source, value = self.observe_current_record(application_id, fact, validation)
        try:
            projection = navigation.observe_source_validation(validation, source.get("content_digest") if value else None)
        except NavigationProjectionUnavailable as exc:
            projection = {"status": "unavailable", "reason": exc.reason_code}
        return {"schema": "adaos.application.registry_current_record_diagnostics.v1", "application_id": application_id,
                "fact": str(fact), "source": source, "projection": projection}

    def recover_current_record_projection(self, application_id: str, fact: ApplicationRecordFact) -> dict[str, Any]:
        """Reproject one verified record without repeating its owner mutation."""
        with mutation_lock(self.lock_path, timeout_s=30.0):
            navigation = self._navigation_projection()
            validation = navigation.current_record_validation_source(application_id, fact)
            source, value = self.observe_current_record(application_id, fact, validation)
            if value is None:
                if source["status"] != "unavailable":
                    navigation.record_rejected_source(validation, source.get("content_digest"))
                return {"status": "rejected", "reason": source["reason"]}
            if isinstance(value, Application):
                from .registry_definition_watch import external_definition_matches, native_record_digest

                external, previous = navigation.pending_external_definition(application_id)
                if external and not external_definition_matches(self, previous, value):
                    navigation.record_rejected_source(validation, source["content_digest"])
                    return {"status": "rejected", "reason": "external_definition_requires_owner_repair"}
                intent = navigation.begin_definition(application_id, value, external_observation=external)
                if external and native_record_digest(validation.path) != source["content_digest"]:
                    return {"status": "rejected", "reason": "external_definition_changed_during_recovery"}
                changed = navigation.finish_definition(intent, value, source["content_digest"])
            else:
                descriptor = navigation.prepare_release_reference(application_id, value.installed_release_digest) if (
                    value.status != "removed") else None
                intent = navigation.begin_installation(value, descriptor)
                changed = navigation.finish_installation(intent, value, descriptor, source["content_digest"])
            return {"status": "recovered", "application_id": application_id, "fact": str(fact), "changed": changed}

    def put_release(self, value: ApplicationRelease) -> ApplicationRelease:
        self._require_release_owner(value)
        path = self._release_path(value.application_id, value.release_digest)
        payload = value.to_dict()
        from adaos.services.contract_evolution.usage import release_usage_locks
        release_usage_locks(value.project_release, application_ref="application:" + value.application_id)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if path.is_file():
                existing, source_digest = self._verified_release_record(value.application_id, value.release_digest)
                if existing.to_dict() != payload:
                    raise ApplicationStoreError("immutable ApplicationRelease conflict")
                self._persist_release_interface(value, payload, existing_source_digest=source_digest)
            else:
                self._persist_release_interface(value, payload)
        # Replaying put repairs a crash between release persistence and this
        # rebuildable usage index. Legacy releases have no usage evidence.
        from adaos.services.contract_evolution.service import ContractEvolutionService
        ContractEvolutionService(self.state_dir).register_application_release(value)
        self._prepare_release_tool_interfaces(value)
        return value

    def import_public_registry_release(
        self,
        application: Application,
        release: ApplicationRelease,
        *,
        stable_release_digest: str | None = None,
        prerelease_release_digest: str | None = None,
        local_publisher_ref: str | None = None,
    ) -> dict[str, Any]:
        """Import one verified public registry projection into local authority.

        This is a catalog hydration boundary, not an installation.  It never
        creates an ApplicationInstallation, RuntimeSelection, grant, credential,
        or local provider binding.  Locally published aggregates cannot be
        overwritten by a registry observation.
        """

        if application.visibility != "public":
            raise ApplicationStoreError(
                "registry Application visibility must be public"
            )
        if application.kind == "project":
            raise ApplicationStoreError(
                "managed Projects cannot be imported as standalone Catalog Applications"
            )
        if bool(stable_release_digest) == bool(prerelease_release_digest):
            raise ApplicationStoreError("registry observation must name exactly one release channel")
        channel = "prerelease" if prerelease_release_digest else "stable"
        channel_digest = prerelease_release_digest or stable_release_digest
        if (
            application.application_id != release.application_id
            or application.publisher_ref != release.publisher_ref
            or application.legacy_project_id != release.project_release.project_id
            or channel_digest != release.release_digest
        ):
            raise ApplicationStoreError(
                f"registry Application, release, and {channel} channel identities differ"
            )
        local_publisher = str(local_publisher_ref or "").strip().lower()
        with mutation_lock(self.lock_path, timeout_s=30.0):
            try:
                observed_channels = self.get_channels(application.application_id).get("channels") or {}
            except FileNotFoundError:
                observed_channels = {}
            if channel == "prerelease" and not observed_channels.get("stable"):
                raise ApplicationStoreError("public prerelease requires an imported Stable baseline")
            try:
                current = self.get_application(application.application_id)
            except FileNotFoundError:
                current = None

            definition_status = "imported"
            if current is not None:
                if (
                    current.publisher_ref != application.publisher_ref
                    or current.legacy_project_id != application.legacy_project_id
                ):
                    raise ApplicationStoreError(
                        "registry Application conflicts with local identity"
                    )
                if current.publisher_ref.lower() == local_publisher:
                    if current.to_dict() != application.to_dict():
                        raise ApplicationStoreError(
                            "registry cannot overwrite a locally published Application"
                        )
                    definition_status = "local_exact"
                elif current.revision > application.revision:
                    definition_status = "newer_local_observation"
                elif current.revision == application.revision:
                    if current.to_dict() != application.to_dict():
                        raise ApplicationStoreError(
                            "registry Application revision has conflicting content"
                        )
                    definition_status = "unchanged"
                else:
                    self._persist_definition(application)
                    definition_status = "updated"
            else:
                if self._project_already_mapped(application):
                    raise ApplicationStoreError("registry Project is already mapped to another Application")
                self._persist_definition(application)

            release_path = self._release_path(
                application.application_id, release.release_digest
            )
            release_payload = release.to_dict()
            if release_path.is_file():
                existing_release, source_digest = self._verified_release_record(application.application_id, release.release_digest)
                if existing_release.to_dict() != release_payload:
                    raise ApplicationStoreError(
                        "immutable registry ApplicationRelease conflict"
                    )
                self._persist_release_interface(release, release_payload, existing_source_digest=source_digest)
                release_status = "unchanged"
            else:
                self._persist_release_interface(release, release_payload)
                release_status = "imported"

            channels_path = self._channel_path(application.application_id)
            channels = (
                self.get_channels(application.application_id)
                if channels_path.is_file()
                else {
                    "schema": "adaos.application.channel_set.v1",
                    "application_id": application.application_id,
                    "revision": 0,
                    "channels": {},
                }
            )
            observed_channel = (channels.get("channels") or {}).get(channel)
            if (
                current is not None
                and current.publisher_ref.lower() == local_publisher
                and observed_channel not in {None, channel_digest}
            ):
                raise ApplicationStoreError(
                    f"registry cannot move a locally published {channel} channel"
                )
            channel_status = "unchanged"
            retire_prerelease = channel == "stable" and channels["channels"].get("prerelease") == channel_digest
            if observed_channel != channel_digest or retire_prerelease:
                updated_channels = dict(channels.get("channels") or {})
                updated_channels[channel] = channel_digest
                if retire_prerelease:
                    updated_channels.pop("prerelease", None)
                self._persist_channels(
                    channels_path, {
                        "schema": "adaos.application.channel_set.v1",
                        "application_id": application.application_id,
                        "revision": int(channels.get("revision") or 0) + 1,
                        "channels": {
                            key: updated_channels[key]
                            for key in sorted(updated_channels)
                        },
                    },
                )
                channel_status = "updated"

        self._prepare_release_tool_interfaces(release)
        return {
            "application_id": application.application_id,
            "release_digest": release.release_digest,
            "definition_status": definition_status,
            "release_status": release_status,
            "channel_status": channel_status,
        }

    def get_release(self, application_id: str, release_digest: str) -> ApplicationRelease:
        return copy.deepcopy(self._verified_release(application_id, release_digest))

    def get_release_tool_interface(
        self, target: ApplicationReleaseExpectation, *, component_ref: str, tool_name: str,
    ) -> dict[str, Any]:
        """Address an authored operation through its immutable release and package."""
        from .registry_navigation import NavigationProjectionUnavailable

        release = self._verified_release(target.application_id, target.release_digest)
        project = release.project_release
        package = next((value for value in project.components
                        if value.kind == "skill" and value.key == component_ref), None)
        dependency = next((value for value in project.resolved_dependencies
                           if value.kind == "skill" and value.key == component_ref), None)
        if package is not None and dependency is not None:
            raise NavigationProjectionUnavailable("release_component_ambiguous")
        if package is not None:
            package_digest, version, manifest_digest = package.digest, package.version, package.manifest_digest
        elif dependency is not None:
            package_digest, version, manifest_digest = dependency.package_digest, dependency.version, None
        else:
            raise FileNotFoundError("Skill component is absent from the exact Application release")
        tool = self._navigation_projection().skill_tool_interface(
            package_digest=package_digest, component_ref=component_ref, version=version,
            manifest_digest=manifest_digest, tool_name=tool_name,
        )
        if tool is None:
            raise NavigationProjectionUnavailable("skill_package_interface_unprepared")
        return {"schema": "adaos.application.release_tool_interface.v1",
                "application_id": target.application_id, "release_digest": target.release_digest,
                "component_ref": component_ref, "tool_name": tool_name,
                "package_digest": package_digest,
                **tool}

    def observe_workspace_release_inputs(self, application_id: str, release_digest: str) -> tuple[str, set[str]]:
        """Return the lifecycle label and skill addresses from one verified release read."""
        release = self._verified_release(application_id, release_digest)
        project = release.project_release
        skills = {item.artifact_id for item in (*project.components, *project.resolved_dependencies)
                  if item.kind == "skill"}
        return release.lifecycle, skills

    def get_release_access_declarations(
        self, application_id: str, release_digest: str, *, verify_release_record: bool = False,
    ) -> ReleaseAccessDeclarations:
        """Return detached declarations from fresh verified release bytes."""
        if verify_release_record:
            release = self._verified_release(application_id, release_digest)
            return copy.deepcopy(ReleaseAccessDeclarations.from_release(release))
        path, content, key = self._release_record_bytes(application_id, release_digest)
        cached = self._cached_release_entry(application_id, release_digest, key)
        if cached is not None and cached.declarations is not None:
            return copy.deepcopy(cached.declarations)
        release = cached.release if cached is not None else None
        if release is None:
            prepared = self._navigation_projection().prepared_release_access_declarations(
                application_id, release_digest, source_bytes_digest="sha256:" + key[1].hex(),
            )
            if prepared is not None:
                # The exact-byte entry remains usable for declaration reads.
                # An execution call still requires a fully verified release.
                self._remember_release_entry(
                    key, _ParsedReleaseEntry(application_id, release_digest, len(content), declarations=prepared),
                )
                return copy.deepcopy(prepared)
            release = self._parse_release_record(application_id, release_digest, path, content, key)
        return copy.deepcopy(ReleaseAccessDeclarations.from_release(release))

    def release_component_keys(self, application_id: str, release_digest: str) -> tuple[tuple[str, str], ...]:
        """Fresh verified membership, without copying permission/contract trees."""
        release = self._verified_release(application_id, release_digest)
        return tuple((item.kind, item.artifact_id) for item in release.project_release.components)

    def get_verified_release_projection(
        self, application_id: str, release_digest: str, *, include_components: bool = False
    ) -> dict[str, Any]:
        """Small detached display projection, never an execution/grant receipt."""
        release = self._verified_release(application_id, release_digest)
        from .release_interface import declared_release_entrypoints

        entrypoint_status, entrypoints, _ = declared_release_entrypoints(release.project_release)
        projection = {"application_id": release.application_id, "release_digest": release.release_digest,
            "version": release.project_release.version, "accepted_candidate_id": release.accepted_candidate_id,
            "catalog": copy.deepcopy(release.project_release.catalog or {}),
            "entrypoint_status": entrypoint_status, "entrypoints": list(entrypoints)}
        if include_components:
            projection["component_keys"] = tuple(
                (item.kind, item.artifact_id) for item in release.project_release.components
            )
        return projection

    def release_has_component(
        self,
        application_id: str,
        release_digest: str,
        *,
        kind: str,
        artifact_id: str,
    ) -> bool:
        """Check fresh verified membership without cloning an entire release."""
        release = self._verified_release(application_id, release_digest)
        return any(
            item.kind == kind and item.artifact_id == artifact_id
            for item in release.project_release.components
        )

    def release_has_runtime_entrypoint(
        self, application_id: str, release_digest: str, presentation_ref: str,
    ) -> bool:
        """Fresh exact-release verification after candidate discovery.

        The projection may have been read before a concurrent cutover. Verify
        the currently selected release, not the latest DEV entrypoints. For
        historical releases without declarations preserve the old definition
        and delivered-component intersection, never broaden to all members.
        """
        release = self._verified_release(application_id, release_digest)
        return self._release_has_runtime_entrypoint(release, presentation_ref)

    def _release_has_runtime_entrypoint(self, release: ApplicationRelease, presentation_ref: str) -> bool:
        from .release_interface import declared_release_entrypoints

        project = release.project_release
        if not any(item.key == presentation_ref for item in project.components):
            return False
        status, entries, _ = declared_release_entrypoints(project)
        if status == "invalid":
            raise ApplicationStoreError("invalid frozen release entrypoint declaration")
        if status == "exact":
            return any(item["presentation_ref"] == presentation_ref for item in entries)
        return any(item["presentation_ref"] == presentation_ref
                   for item in self.get_application(release.application_id).entrypoints)

    def observe_release_component(self, application_id: str, release_digest: str, *, kind: str, artifact_id: str,
                                  runtime_entrypoint: bool = False) -> ReleaseComponentObservation:
        """Read/verify immutable source once; expose no release or grant body."""
        release, source_digest = self._verified_release_record(application_id, release_digest)
        return self._release_component_observation(release, source_digest, kind=kind, artifact_id=artifact_id,
                                                    runtime_entrypoint=runtime_entrypoint)

    def observe_release_interface_source(
        self, application_id: str, release_digest: str, *, scenario_id: str | None = None,
    ) -> ReleaseInterfaceSource:
        """Verify native bytes and supply the matching normalized release identity."""
        path, content, key = self._release_record_bytes(application_id, release_digest)
        cached = self._cached_release_entry(application_id, release_digest, key)
        release = cached.release if cached is not None else None
        if release is None:
            release = self._parse_release_record(application_id, release_digest, path, content, key)
        record_digest = cached.record_digest if cached is not None else None
        if record_digest is None:
            record_digest = canonical_payload_digest(release.to_dict())
            self._remember_release_entry(key, _ParsedReleaseEntry(application_id, release_digest, len(content),
                                                                 release=release, record_digest=record_digest))
        component = (self._release_component_observation(release, "sha256:" + key[1].hex(), kind="scenario", artifact_id=scenario_id)
                     if scenario_id is not None else None)
        return ReleaseInterfaceSource(copy.deepcopy(release), record_digest, component)

    def _release_component_observation(
        self, release: ApplicationRelease, source_digest: str, *, kind: str, artifact_id: str, runtime_entrypoint: bool = False,
    ) -> ReleaseComponentObservation:
        component_ref = f"{kind}:{artifact_id}"
        member = any(item.key == component_ref for item in release.project_release.components)
        entrypoint = self._release_has_runtime_entrypoint(release, component_ref) if runtime_entrypoint else None
        return ReleaseComponentObservation(release.application_id, release.release_digest, component_ref, source_digest,
                                           release.lifecycle, release.accepted_candidate_id, member, entrypoint)

    def release_owns_source(self, application_id: str, release_digest: str, source_ref: str) -> bool:
        """Verified declared ownership, without copying a full release contract."""
        lock = self._verified_release(application_id, release_digest).project_release.composition_lock
        return bool(lock and any(member.ref == source_ref and member.lifecycle != "shared"
                                 for member in lock.members))

    def _verified_release(self, application_id: str, release_digest: str) -> ApplicationRelease:
        return self._verified_release_record(application_id, release_digest)[0]

    def _release_record_bytes(self, application_id: str, release_digest: str) -> tuple[Path, bytes, tuple[str, bytes]]:
        path = self._release_path(application_id, release_digest)
        # Re-read exact bytes on every admission. Cache only validated parsing,
        # never a runtime selection or authority decision; byte changes force
        # full validation even with a forged unchanged filesystem timestamp.
        try:
            content = path.read_bytes()
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) or not path.is_file():
                raise FileNotFoundError(f"ApplicationRelease not found: {application_id}@{release_digest}") from exc
            raise ApplicationStoreError(f"cannot read Application record {path.name}") from exc
        return path, content, (str(path), hashlib.sha256(content).digest())

    @staticmethod
    def _cached_release_entry(application_id: str, release_digest: str, key: tuple[str, bytes]) -> _ParsedReleaseEntry | None:
        with _VERIFIED_RELEASE_CACHE_LOCK:
            cached = _VERIFIED_RELEASE_CACHE.get(key)
            if cached is not None:
                if (cached.application_id, cached.release_digest) != (application_id, release_digest):
                    raise ApplicationStoreError("ApplicationRelease path identity mismatch")
                _VERIFIED_RELEASE_CACHE.move_to_end(key)
            return cached

    @staticmethod
    def _remember_release_entry(key: tuple[str, bytes], entry: _ParsedReleaseEntry) -> None:
        with _VERIFIED_RELEASE_CACHE_LOCK:
            previous = _VERIFIED_RELEASE_CACHE.get(key)
            if (previous is not None and previous.release is not None
                    and (entry.release is None or (previous.record_digest is not None and entry.record_digest is None))):
                return
            _VERIFIED_RELEASE_CACHE[key] = entry
            _VERIFIED_RELEASE_CACHE.move_to_end(key)
            while len(_VERIFIED_RELEASE_CACHE) > _VERIFIED_RELEASE_CACHE_LIMIT or sum(
                item.byte_count for item in _VERIFIED_RELEASE_CACHE.values()
            ) > _VERIFIED_RELEASE_CACHE_BYTES:
                _VERIFIED_RELEASE_CACHE.popitem(last=False)

    @staticmethod
    def _parse_release_record(application_id: str, release_digest: str, path: Path,
                              content: bytes, key: tuple[str, bytes]) -> ApplicationRelease:
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ApplicationStoreError(f"cannot read Application record {path.name}") from exc
        if not isinstance(payload, Mapping):
            raise ApplicationStoreError(f"Application record {path.name} is not an object")
        value = ApplicationRelease.from_mapping(payload)
        if value.application_id != application_id or value.release_digest != release_digest:
            raise ApplicationStoreError("ApplicationRelease path identity mismatch")
        ApplicationStore._remember_release_entry(key, _ParsedReleaseEntry(application_id, release_digest,
                                                                         len(content), release=value))
        return value

    def _verified_release_record(self, application_id: str, release_digest: str) -> tuple[ApplicationRelease, str]:
        path, content, key = self._release_record_bytes(application_id, release_digest)
        cached = self._cached_release_entry(application_id, release_digest, key)
        value = cached.release if cached is not None else None
        if value is None:
            value = self._parse_release_record(application_id, release_digest, path, content, key)
        return value, "sha256:" + key[1].hex()

    def get_release_summary(self, application_id: str, release_digest: str) -> dict[str, Any]:
        """Read only immutable release fields required by catalog projections."""

        prepared = self._navigation_projection().prepared_release_summary(application_id, release_digest)
        if prepared is not None:
            return prepared
        # Exact-id compatibility/recovery read, never a release-history scan.
        # Execution and trust admission continue to use byte-bound validation.
        from .release_interface import release_summary_payload

        path = self._release_path(application_id, release_digest)
        if not path.is_file():
            raise FileNotFoundError(f"ApplicationRelease not found: {application_id}@{release_digest}")
        raw = _read(path)
        observed_application_id = str(raw.get("application_id") or "")
        observed_digest = str(raw.get("release_digest") or "")
        if observed_application_id != application_id or observed_digest != release_digest:
            raise ApplicationStoreError("ApplicationRelease path identity mismatch")
        return release_summary_payload(raw)

    def list_release_digests(self, application_id: str) -> tuple[str, ...]:
        """File identities for receipt lookup. Read the selected release to verify its contents."""
        parent = self.root / "releases" / _key(application_id)
        return tuple(sorted("sha256:" + path.stem for path in parent.glob("*.json")
                            if len(path.stem) == 64 and all(char in "0123456789abcdef" for char in path.stem)))

    def list_releases(self, application_id: str, *, source_digests: dict[str, str] | None = None) -> tuple[ApplicationRelease, ...]:
        parent = self.root / "releases" / _key(application_id)
        if not parent.is_dir():
            return ()
        observed_source_digests: dict[Path, str] | None = {} if source_digests is not None else None
        exact_source_digests: dict[str, str] = {}
        values = []
        for path in parent.glob("*.json"):
            value = ApplicationRelease.from_mapping(_read(path, source_digests=observed_source_digests))
            if value.application_id != application_id:
                raise ApplicationStoreError("ApplicationRelease collection identity mismatch")
            if observed_source_digests is not None and path == self._release_path(application_id, value.release_digest):
                exact_source_digests[value.release_digest] = "sha256:" + observed_source_digests[path]
            values.append(value)
        if source_digests is not None:
            counts = Counter(value.release_digest for value in values)
            source_digests.update({digest: fingerprint for digest, fingerprint in exact_source_digests.items()
                                   if counts[digest] == 1})
        return tuple(sorted(values, key=lambda item: (item.project_release.version, item.release_digest)))

    def _channel_path(self, application_id: str) -> Path:
        return self._records_dir / "channels" / f"{_key(application_id)}.json"

    @staticmethod
    def _validate_channel_set(
        payload: Mapping[str, Any], *, application_id: str | None = None
    ) -> dict[str, Any]:
        observed_application_id = str(payload.get("application_id") or "")
        if (
            payload.get("schema") != "adaos.application.channel_set.v1"
            or not observed_application_id
            or (
                application_id is not None
                and observed_application_id != application_id
            )
        ):
            raise ApplicationStoreError("unsupported Application channel set")
        channels = payload.get("channels")
        if not isinstance(channels, Mapping) or set(channels) - {
            "stable",
            "prerelease",
        }:
            raise ApplicationStoreError("Application channel set is invalid")
        return dict(payload)

    def list_channel_sets(self) -> dict[str, dict[str, Any]]:
        """Load channel projections once for bounded catalog construction."""

        parent = self.root / "channels"
        if not parent.is_dir():
            return {}
        result: dict[str, dict[str, Any]] = {}
        for path in parent.glob("*.json"):
            payload = self._validate_channel_set(_read(path))
            application_id = str(payload["application_id"])
            if application_id in result:
                raise ApplicationStoreError(
                    "duplicate Application channel set identity"
                )
            result[application_id] = payload
        return result

    def read_navigation_channel_sets(
        self, *, prepared_sources: Iterable[ChannelSetSource] = (),
        observed_digests: Mapping[Path, str] | None = None, preferred_applications: Iterable[str] = (),
        check_cancelled: Callable[[], None] = lambda: None,
    ) -> tuple[dict[str, ChannelSetSource], dict[Path, str], set[str]]:
        from .registry_channel_set_sources import ChannelSetSource

        prepared = {self._channel_path(source.application_id): source for source in prepared_sources}
        paths = (list(observed_digests) if observed_digests is not None else (self.root / "channels").glob("*.json"))
        preferred = {self._channel_path(app_id) for app_id in preferred_applications}
        if preferred:
            paths = sorted(paths, key=lambda path: path not in preferred)
        observed = observed_digests or {}
        sources = {}
        digests = {}
        reused = set()
        for path in paths:
            check_cancelled()
            previous = prepared.get(path)
            digest = observed.get(path)
            content = None
            if previous is None or digest != previous.content_digest.removeprefix("sha256:"):
                try:
                    content = path.read_bytes()
                except OSError as exc:
                    raise ApplicationStoreError("cannot read Application channel set") from exc
                digest = hashlib.sha256(content).hexdigest()
            if previous is not None and digest == previous.content_digest.removeprefix("sha256:"):
                source = previous
                reused.add(source.application_id)
            else:
                assert content is not None
                payload = self._validate_channel_set(_read(path, source=content))
                source = ChannelSetSource.observe(payload, "sha256:" + digest)
                if self._channel_path(source.application_id) != path:
                    raise ApplicationStoreError("Application channel set path identity mismatch")
            sources[source.application_id] = source
            digests[path] = digest
        return sources, digests, reused

    def get_channels(self, application_id: str) -> dict[str, Any]:
        return self._read_channel_set(application_id)

    def observe_publisher_channels(self, application: Application) -> Mapping[str, Any]:
        """Read current channel pointers for a definition observed in this read."""
        return self._read_channel_set(application)["channels"]

    def _read_channel_set(
        self, application_id: str | Application, *, source_digests: dict[Path, str] | None = None,
    ) -> dict[str, Any]:
        if isinstance(application_id, Application):
            application_id = application_id.application_id
        else:
            self.get_application(application_id)
        path = self._channel_path(application_id)
        try:
            value = _read(path, missing_message=f"Application channel set not found: {application_id}",
                          source_digests=source_digests)
        except FileNotFoundError:
            return {"schema": "adaos.application.channel_set.v1", "application_id": application_id, "revision": 0, "channels": {}}
        return self._validate_channel_set(value, application_id=application_id)

    def _persist_channels(self, path: Path, value: Mapping[str, Any]) -> None:
        projection = self._navigation_projection()
        application_id = str(value["application_id"])
        descriptors = [
            descriptor for release_digest in set((value.get("channels") or {}).values()) if release_digest
            if (descriptor := projection.prepare_release_reference(application_id, release_digest)) is not None
        ]
        intent = projection.begin_channels(application_id)
        digest = atomic_write_json(path, value, content_digest=True)
        if digest is None:
            raise ApplicationStoreError("Application channel source digest was not recorded")
        projection.finish_channels(intent, value, descriptors, digest)

    def set_channel(
        self,
        application_id: str,
        channel: str,
        release_digest: str | None,
        *,
        expected_release_digest: str | None,
    ) -> dict[str, Any]:
        channel_id = str(channel or "").strip().lower()
        if channel_id not in {"stable", "prerelease"}:
            raise ApplicationStoreError("Application channel must be stable or prerelease")
        if release_digest is not None:
            self.get_release(application_id, release_digest)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            payload = self.get_channels(application_id)
            channels = dict(payload.get("channels") or {})
            observed = channels.get(channel_id)
            if observed == release_digest:
                return payload
            if observed != expected_release_digest:
                raise ApplicationChannelConflict(expected=expected_release_digest, observed=observed)
            if release_digest is None:
                channels.pop(channel_id, None)
            else:
                channels[channel_id] = release_digest
            updated = {
                "schema": "adaos.application.channel_set.v1",
                "application_id": application_id,
                "revision": int(payload.get("revision") or 0) + 1,
                "channels": {key: channels[key] for key in sorted(channels)},
            }
            self._persist_channels(self._channel_path(application_id), updated)
            return updated

    def _save_revisioned(
        self,
        collection: str,
        identity: str,
        value: Any,
        *,
        expected_revision: int,
        loader: Callable[[Mapping[str, Any]], Any],
    ) -> Any:
        path = self._current_path(collection, identity)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            current = loader(_read(path)) if path.is_file() else None
            observed = current.revision if current is not None else 0
            if expected_revision != observed:
                raise ApplicationRevisionConflict(expected=expected_revision, observed=observed)
            if value.revision != observed + 1:
                raise ApplicationStoreError("record revision must advance by exactly one")
            if collection == "installations":
                self._persist_installation(path, value)
            elif collection == "application_access_grants":
                if current is not None and (
                    current.application_id != value.application_id or current.subject_ref != value.subject_ref
                ):
                    raise ApplicationStoreError("Application access grant identity is immutable")
                projection = self._navigation_projection()
                # Publish the exact app/subject obligation *before* the
                # authoritative file commit. A crash cannot leave a stale
                # prepared allow or a false empty grant set.
                intent = projection.begin_access_grant(value)
                digest = atomic_write_json(path, value.to_dict(), content_digest=True)
                if digest is None:
                    raise ApplicationStoreError("Application grant source digest was not recorded")
                # One bounded stat can now invalidate authorization input
                # caches for unprepared compatibility consumers. Prepared
                # current reads use the addressed intent+reference cut.
                atomic_write_json(
                    self.root / collection / ".collection-revision.json",
                    {
                        "schema": "adaos.application.collection_revision.v1",
                        "changed_at_ns": time.time_ns(),
                    },
                )
                projection.finish_access_grant(intent, value, digest)
            else:
                atomic_write_json(path, value.to_dict())
            return value

    def get_installation(self, application_id: str) -> ApplicationInstallation:
        path = self._current_path("installations", application_id)
        value = ApplicationInstallation.from_mapping(
            _read(path, missing_message=f"ApplicationInstallation not found: {application_id}"),
        )
        if value.application_id != application_id:
            raise ApplicationStoreError("ApplicationInstallation path identity mismatch")
        return value

    def list_installations(self) -> tuple[ApplicationInstallation, ...]:
        return tuple(sorted(self._list_current("installations", ApplicationInstallation.from_mapping), key=lambda item: item.application_id))

    def addressed_component_installations(
        self, component_refs: frozenset[str],
    ) -> tuple[ApplicationInstallation, ...] | None:
        """Verify matching owner records between two scoped index reads."""
        from .registry_navigation import InstallationCandidate, NavigationProjectionUnavailable

        navigation = self._navigation_projection()
        matches = navigation.installed_component_candidates(component_refs)
        if matches is None:
            return None
        by_installation: dict[InstallationCandidate, set[str]] = {}
        for ref, candidate in matches:
            by_installation.setdefault(candidate, set()).add(ref)
        installations = []
        for candidate, refs in by_installation.items():
            try:
                current = self.get_installation(candidate.application_id)
            except (FileNotFoundError, ApplicationStoreError, ValueError) as exc:
                raise NavigationProjectionUnavailable("installed_component_source_unavailable") from exc
            observed = {item["component_ref"] for item in current.component_refs} & component_refs
            if (current.status == "removed" or current.revision != candidate.revision
                    or current.installed_release_digest != candidate.release_digest or observed != refs):
                raise NavigationProjectionUnavailable("installed_component_source_changed")
            installations.append(current)
        if navigation.installed_component_candidates(component_refs) != matches:
            raise NavigationProjectionUnavailable("installed_component_membership_changed")
        return tuple(sorted(installations, key=lambda item: item.application_id))

    def save_installation(self, value: ApplicationInstallation, *, expected_revision: int) -> ApplicationInstallation:
        self.get_application(value.application_id)
        saved = self._save_revisioned("installations", value.application_id, value, expected_revision=expected_revision, loader=ApplicationInstallation.from_mapping)
        self._prepare_installed_tool_interfaces(saved)
        return saved

    def _prepare_installed_tool_interfaces(self, installation: ApplicationInstallation) -> None:
        if installation.status == "removed" or not any(
            item["component_ref"].startswith("skill:") for item in installation.component_refs
        ):
            return
        try:
            release = self._verified_release(installation.application_id, installation.installed_release_digest)
        except (OSError, ApplicationStoreError, ValueError) as exc:
            _log.info("Installed tool interface source unavailable application=%s error_type=%s",
                      installation.application_id, type(exc).__name__)
            return
        self._prepare_release_tool_interfaces(release)

    def _persist_installation(self, path: Path, value: ApplicationInstallation) -> None:
        projection = self._navigation_projection()
        descriptor = projection.prepare_release_reference(value.application_id, value.installed_release_digest) if (
            value.status != "removed") else None
        intent = projection.begin_installation(value, descriptor)
        digest = atomic_write_json(path, value.to_dict(), content_digest=True)
        if digest is None:
            raise ApplicationStoreError("Application installation source digest was not recorded")
        projection.finish_installation(intent, value, descriptor, digest)

    def save_installations_batch(
        self,
        values: tuple[ApplicationInstallation, ...],
        *,
        expected_revisions: Mapping[str, int],
    ) -> tuple[ApplicationInstallation, ...]:
        """Commit a reviewed provider/consumer rebinding set under one CAS lock."""

        ordered = tuple(sorted(values, key=lambda item: item.application_id))
        identities = [item.application_id for item in ordered]
        if not ordered or len(identities) != len(set(identities)):
            raise ApplicationStoreError(
                "installation batch must contain unique Application identities"
            )
        if set(expected_revisions) != set(identities):
            raise ApplicationStoreError(
                "installation batch expected revisions do not match its identities"
            )
        for value in ordered:
            self.get_application(value.application_id)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            paths = {
                value.application_id: self._current_path("installations", value.application_id)
                for value in ordered
            }
            for value in ordered:
                path = paths[value.application_id]
                current = ApplicationInstallation.from_mapping(_read(path)) if path.is_file() else None
                observed = current.revision if current is not None else 0
                expected = int(expected_revisions[value.application_id])
                if expected != observed:
                    raise ApplicationRevisionConflict(expected=expected, observed=observed)
                if value.revision != observed + 1:
                    raise ApplicationStoreError(
                        "installation batch revisions must advance by exactly one"
                    )
            for value in ordered:
                self._persist_installation(paths[value.application_id], value)
        for value in ordered:
            self._prepare_installed_tool_interfaces(value)
        return ordered

    def get_subscription(self, application_id: str) -> ApplicationSubscription:
        path = self._current_path("subscriptions", application_id)
        return ApplicationSubscription.from_mapping(
            _read(path, missing_message=f"ApplicationSubscription not found: {application_id}"),
        )

    def list_subscriptions(self) -> tuple[ApplicationSubscription, ...]:
        return tuple(sorted(self._list_current("subscriptions", ApplicationSubscription.from_mapping), key=lambda item: item.application_id))

    def save_subscription(self, value: ApplicationSubscription, *, expected_revision: int) -> ApplicationSubscription:
        self.get_application(value.application_id)
        return self._save_revisioned("subscriptions", value.application_id, value, expected_revision=expected_revision, loader=ApplicationSubscription.from_mapping)

    def _selection_identity(self, webspace_id: str, application_id: str) -> str:
        return f"{webspace_id}:{application_id}"

    def get_runtime_selection(self, webspace_id: str, application_id: str) -> RuntimeSelection:
        from .runtime_channel import ApplicationRuntimeChannel

        channel = ApplicationRuntimeChannel(self.state_dir, application_id).read()
        if channel is not None:
            selected = next((item for item in channel if item.webspace_id == webspace_id), None)
            if selected is None:
                raise FileNotFoundError(f"RuntimeSelection not found: {webspace_id}:{application_id}")
            return selected
        identity = self._selection_identity(webspace_id, application_id)
        path = self._current_path("runtime_selections", identity)
        if not path.is_file():
            raise FileNotFoundError(f"RuntimeSelection not found: {identity}")
        value = RuntimeSelection.from_mapping(_read(path))
        if value.webspace_id != webspace_id or value.application_id != application_id:
            raise ApplicationStoreError("RuntimeSelection path identity mismatch")
        return value

    def list_runtime_selections(self) -> tuple[RuntimeSelection, ...]:
        return self.runtime_selection_snapshot(include_pending=False)[0]

    def list_webspace_runtime_selections(
        self, webspace_id: str, *, require_addressed: bool = False,
    ) -> tuple[RuntimeSelection, ...]:
        """Read and verify only the placements belonging to one Webspace."""
        from .registry_navigation import NavigationProjectionUnavailable

        navigation = self._navigation_projection()
        candidates = navigation.selections_for_webspace(webspace_id)
        if candidates is None:
            if require_addressed:
                raise NavigationProjectionUnavailable("workspace_selection_projection_unprepared")
            # Compatibility for bootstrap/standalone stores with no prepared
            # profile. A dirty current scope raises rather than using it.
            started = time.perf_counter()
            all_values = self.list_runtime_selections()
            _log.info("workspace selection compatibility scan webspace=%s records=%s elapsed_ms=%.3f",
                      webspace_id, len(all_values), (time.perf_counter() - started) * 1000)
            return tuple(item for item in all_values if item.webspace_id == webspace_id)
        try:
            values = tuple(self.get_runtime_selection(webspace_id, item.application_id) for item in candidates)
        except FileNotFoundError as exc:
            raise NavigationProjectionUnavailable("workspace_selection_authority_changed") from exc
        if values != candidates or navigation.selections_for_webspace(webspace_id) != candidates:
            raise NavigationProjectionUnavailable("workspace_selection_authority_changed")
        return values

    def detach_runtime_placement(self, expected: RuntimeSelection, *, timeout_s: float = 30.0) -> str:
        """Owner CAS for a single placement; retain an application-wide edition."""
        from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict

        with mutation_lock(self.lock_path, timeout_s=timeout_s):
            channel = ApplicationRuntimeChannel(self.state_dir, expected.application_id)
            snapshot = self.read_application_runtime_channel(expected.application_id, require_addressed=True)
            values = snapshot.placements
            current = snapshot.placement(expected.webspace_id)
            if current is None:
                return "absent"
            if current != expected:
                raise RuntimeChannelConflict("Application placement changed before detachment")
            # The current channel owns its transaction. Migration-era
            # selections, when present, initialize it from the verified
            # addressed Application cut, never a global scan.
            return channel.detach_placement(expected, legacy=values, expected_channel=snapshot.review_payload())

    detach_redundant_runtime_placement = detach_runtime_placement

    def list_application_runtime_selections(
        self, application_id: str, *, authority_only: bool = False, require_addressed: bool = False,
    ) -> tuple[RuntimeSelection, ...]:
        """Read one authority channel, preserving its empty removal tombstone."""
        from .runtime_channel import ApplicationRuntimeChannel

        values = ApplicationRuntimeChannel(self.state_dir, application_id).read()
        if values is None:
            values = self._legacy_application_runtime_selections(
                application_id, authority_only=authority_only, require_addressed=require_addressed,
            )
        return tuple(sorted(values, key=lambda item: item.webspace_id))

    def _legacy_application_runtime_selections(
        self, application_id: str, *, authority_only: bool, require_addressed: bool,
    ) -> tuple[RuntimeSelection, ...]:
        candidates = None if authority_only else self._navigation_projection().selections_for_application(application_id)
        if candidates is None:
            if require_addressed:
                from .registry_navigation import NavigationProjectionUnavailable

                raise NavigationProjectionUnavailable("application_selection_projection_unprepared")
            return tuple(item for item in self._list_current("runtime_selections", RuntimeSelection.from_mapping)
                         if item.application_id == application_id)
        # Migration-era JSON selections are addressed by Webspace and
        # Application after indexed discovery, never a prepared global scan.
        return self._verify_indexed_legacy_selections(candidates)

    def _verify_indexed_legacy_selections(self, candidates: tuple[RuntimeSelection, ...]) -> tuple[RuntimeSelection, ...]:
        values = tuple(self.get_runtime_selection(item.webspace_id, item.application_id) for item in candidates)
        if values != candidates:
            raise ApplicationStoreError("RuntimeSelection changed during indexed lookup")
        return values

    def read_application_runtime_channel(
        self, application_id: str, *, authority_only: bool = False, require_addressed: bool = False,
    ) -> RuntimeChannelSnapshot:
        """Read the exact edition and its real placements, including retirement."""
        return self.observe_application_runtime_channel(
            application_id, authority_only=authority_only, require_addressed=require_addressed,
            include_pending=False,
        ).snapshot

    def observe_application_runtime_channel(
        self, application_id: str, *, authority_only: bool = False, require_addressed: bool = False,
        include_pending: bool = True,
    ) -> RuntimeChannelObservation:
        """One exact authority read, including the native transition fence."""
        from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelSnapshot, RuntimeChannelObservation

        channel = ApplicationRuntimeChannel(self.state_dir, application_id)
        observation = channel.observe_snapshot(include_pending=include_pending)
        if observation.snapshot is not None:
            return observation
        values = self._legacy_application_runtime_selections(
            application_id, authority_only=authority_only, require_addressed=require_addressed,
        )
        # An initializer may have installed a native authority while the
        # migration records were read. Its real cut takes precedence.
        observation = channel.observe_snapshot(include_pending=include_pending)
        return (observation if observation.snapshot is not None else
                RuntimeChannelObservation(RuntimeChannelSnapshot.from_legacy(application_id, values)))

    def runtime_selection_snapshot(
        self, *, include_pending: bool = True, pending_application_ids: set[str] | None = None,
        channel_snapshots: dict[str, RuntimeChannelSnapshot] | None = None,
        channel_record_keys: set[str] | None = None,
        preparation: RuntimeChannelCatalogPreparation | None = None,
        legacy_application_ids: tuple[str, ...] | None = None,
    ) -> tuple[tuple[RuntimeSelection, ...], tuple[RuntimeSelection | SelectedRuntimeEdition, ...]]:
        """Combine live channels and legacy projections with one channel scan."""
        from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelSnapshot, runtime_channel_record_key

        channels, pending, native_application_ids = ApplicationRuntimeChannel.read_catalog_snapshot(
            self.state_dir, include_pending=include_pending,
            **({"pending_application_ids": pending_application_ids} if pending_application_ids is not None else {}),
            **({"channel_snapshots": channel_snapshots} if channel_snapshots is not None else {}),
            **({"record_keys": channel_record_keys} if channel_record_keys is not None else {}),
            **({"preparation": preparation} if preparation is not None else {}),
        )
        # An empty channel is an authoritative removal tombstone and must mask
        # legacy JSON projections just as a selected channel does.
        legacy_keys = (channel_record_keys - {runtime_channel_record_key(identity) for identity in native_application_ids}
                       if channel_record_keys is not None else None)
        legacy = []
        if legacy_application_ids is not None:
            from .registry_navigation import NavigationProjectionUnavailable

            missing = tuple(identity for identity in legacy_application_ids if identity not in native_application_ids)
            candidates = self._navigation_projection().selections_for_applications(missing)
            if candidates is None:
                raise NavigationProjectionUnavailable("application_selection_projection_unprepared")
            legacy = list(self._verify_indexed_legacy_selections(candidates))
        elif legacy_keys is None or legacy_keys:
            legacy = [item for item in self._list_current("runtime_selections", RuntimeSelection.from_mapping)
                      if item.application_id not in native_application_ids
                      and (legacy_keys is None or runtime_channel_record_key(item.application_id) in legacy_keys)]
        if channel_snapshots is not None:
            grouped: dict[str, list[RuntimeSelection]] = {}
            for value in legacy:
                grouped.setdefault(value.application_id, []).append(value)
            channel_snapshots.update((identity, RuntimeChannelSnapshot.from_legacy(identity, items))
                                     for identity, items in grouped.items())
        values = legacy + list(channels)
        return tuple(sorted(values, key=lambda item: (item.webspace_id, item.application_id))), pending

    def runtime_channel_catalog_snapshot(
        self, *, include_pending: bool = True, pending_application_ids: set[str] | None = None,
        channel_record_keys: set[str] | None = None,
        preparation: RuntimeChannelCatalogPreparation | None = None,
        legacy_application_ids: tuple[str, ...] | None = None,
    ) -> tuple[tuple[RuntimeChannelSnapshot, ...], tuple[RuntimeSelection | SelectedRuntimeEdition, ...]]:
        """Read each native channel once, with exact record keys for serving."""
        snapshots: dict[str, RuntimeChannelSnapshot] = {}
        _, pending = self.runtime_selection_snapshot(
            include_pending=include_pending, pending_application_ids=pending_application_ids,
            channel_snapshots=snapshots,
            channel_record_keys=channel_record_keys,
            preparation=preparation,
            **({"legacy_application_ids": legacy_application_ids} if legacy_application_ids is not None else {}),
        )
        return tuple(snapshots[identity] for identity in sorted(snapshots)), pending

    def _verify_catalog_installations(
        self, facts: tuple[DesktopInstallationFact, ...],
    ) -> tuple[ApplicationInstallation, ...]:
        from .registry_navigation import NavigationProjectionUnavailable

        installations = tuple(self.get_installation(fact.application_id) for fact in facts)
        if any((value.revision, value.installed_release_digest, value.status) !=
               (fact.revision, fact.installed_release_digest, fact.status)
               for fact, value in zip(facts, installations, strict=True)):
            raise NavigationProjectionUnavailable("installation_catalog_source_changed")
        return installations

    @observe_read("application_registry.catalog_runtime_sources")
    def observe_catalog_runtime_sources(
        self, application_ids: tuple[str, ...], sources: CatalogRuntimeSources, *, pending_application_ids: set[str],
    ) -> tuple[tuple[ApplicationInstallation, ...], tuple[RuntimeChannelSnapshot, ...]]:
        """Verify the page's native installation and channel candidates."""
        from .registry_navigation import NavigationProjectionUnavailable
        from .runtime_channel import runtime_channel_record_key

        archived_ids = {snapshot.application_id for snapshot in sources.empty_channels}
        try:
            installations = self._verify_catalog_installations(sources.installations)
            snapshots, _ = self.runtime_channel_catalog_snapshot(
                include_pending=False, pending_application_ids=pending_application_ids,
                channel_record_keys={runtime_channel_record_key(identity) for identity in sources.channel_application_ids},
                legacy_application_ids=tuple(identity for identity in application_ids if identity not in archived_ids),
            )
        except (OSError, ApplicationStoreError, TypeError, ValueError) as exc:
            raise NavigationProjectionUnavailable("installation_catalog_source_unavailable") from exc
        return installations, (*snapshots, *sources.empty_channels)

    def observe_installed_catalog(
        self, *, pending_application_ids: set[str], require_addressed: bool = False, include_all_channels: bool = False,
    ) -> tuple[tuple[ApplicationInstallation, ...], tuple[RuntimeChannelSnapshot, ...]]:
        """Verify native installations and their live channels in one prepared catalog cut."""
        from .registry_navigation import NavigationProjectionUnavailable, record_application_inventory_fallback
        from .runtime_channel import runtime_channel_record_key

        navigation = self._navigation_projection()
        reason = "installation_profile_unprepared"
        for _attempt in range(2):
            try:
                cut = navigation.lifecycle_runtime_cut(
                    (), include_removed_installations=False, include_all_empty_channels=include_all_channels,
                )
                if cut is None:
                    break
                if cut.pending_installations:
                    reason = "installation_catalog_membership_changing"
                    continue
                installations = self._verify_catalog_installations(cut.installations)
                pending: set[str] = set()
                identities = set(cut.channel_application_ids) | {value.application_id for value in installations}
                snapshots, _ = self.runtime_channel_catalog_snapshot(
                    include_pending=False, pending_application_ids=pending,
                    channel_record_keys={runtime_channel_record_key(identity) for identity in identities},
                    **({"legacy_application_ids": tuple(sorted(identities))} if require_addressed else {}),
                )
                if navigation.catalog_cut_current(cut.generation, epoch_id=cut.epoch_id):
                    pending_application_ids.update(pending)
                    # Preserve retired revisions and their mask over legacy
                    # placements. Installed channels still get a native read.
                    archived = (channel for channel in cut.empty_channels if channel.application_id not in identities)
                    return installations, tuple(sorted((*snapshots, *archived), key=lambda channel: channel.application_id))
                reason = "installation_catalog_membership_changing"
            except NavigationProjectionUnavailable as exc:
                reason = exc.reason_code
            except (OSError, ApplicationStoreError, TypeError, ValueError):
                reason = "installation_catalog_source_unavailable"
        if require_addressed:
            raise NavigationProjectionUnavailable(reason)
        record_application_inventory_fallback(self.state_dir, "installed_catalog")
        installations = tuple(item for item in self.list_installations() if item.status != "removed")
        snapshots, _ = self.runtime_channel_catalog_snapshot(include_pending=False, pending_application_ids=pending_application_ids)
        return installations, snapshots

    def list_selected_runtime_editions(self) -> tuple[SelectedRuntimeEdition, ...]:
        """Maintenance observation of one logical edition per native channel."""
        snapshots, _ = self.runtime_channel_catalog_snapshot(include_pending=False)
        return tuple(snapshot.selected_edition for snapshot in snapshots if snapshot.selected_edition is not None)

    def save_runtime_selection(self, value: RuntimeSelection, *, expected_revision: int,
                               join_existing: bool = False, expected_edition_revision: int | None = None,
                               expected_channel: Mapping | None = None,
                               authorize: Callable[[], None] | None = None,
                               placement_receipts: list[RuntimePlacementReceipt] | None = None) -> RuntimeSelection:
        from .runtime_channel import ApplicationRuntimeChannel

        self.get_application(value.application_id)
        with mutation_lock(self.lock_path):
            channel = ApplicationRuntimeChannel(self.state_dir, value.application_id)
            legacy = () if channel.read_snapshot() is not None else self._legacy_application_runtime_selections(
                value.application_id, authority_only=True, require_addressed=False)
            return channel.select(value, expected_revision=expected_revision, legacy=legacy,
                                  join_existing=join_existing, expected_edition_revision=expected_edition_revision,
                                  **({"expected_channel": expected_channel} if expected_channel is not None else {}),
                                  **({"authorize": authorize} if authorize is not None else {}),
                                  **({"placement_receipts": placement_receipts} if placement_receipts is not None else {}))

    def save_installed_runtime_edition(self, value: SelectedRuntimeEdition, *, expected: RuntimeChannelSnapshot,
                                       expected_installation_revision: int) -> SelectedRuntimeEdition:
        """One owner reconciliation, bound to its actual installed release."""
        from .runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
        if value.source != "stable_installation" or value.runtime_root_ref != "workspace":
            raise RuntimeChannelConflict("Installed edition must use the Workspace runtime")
        with mutation_lock(self.lock_path):
            self.get_release(value.application_id, value.release_digest)
            installation = self.get_installation(value.application_id)
            if (installation.revision != expected_installation_revision or installation.status != "active"
                    or installation.installed_release_digest != value.release_digest):
                raise RuntimeChannelConflict("Installation changed before edition reconciliation")
            return ApplicationRuntimeChannel(self.state_dir, value.application_id).reconcile_edition(
                value, expected=expected)

    def get_operation(self, operation_id: str) -> ApplicationOperation:
        path = self._current_path("operations", operation_id)
        if not path.is_file():
            raise FileNotFoundError(f"ApplicationOperation not found: {operation_id}")
        value = ApplicationOperation.from_mapping(_read(path))
        if value.operation_id != operation_id:
            raise ApplicationStoreError("ApplicationOperation path identity mismatch")
        return value

    def latest_application_operation(
        self, application_id: str, *, action: str | None = None, release_digest: str | None = None,
        require_addressed: bool = False,
    ) -> ApplicationOperation | None:
        """Current exact owner record, optionally for one action/release.

        The prepared relation supplies only candidates. A pending effect is
        observed from its exact owner record (not a cached status), and an
        absence is qualified by the same addressed relation on return.
        """
        if (action is None) != (release_digest is None):
            raise ValueError("an exact action and release digest must be supplied together")
        return next(iter(self.list_operations(application_id,
            actions=(action,) if action is not None else None, release_digest=release_digest,
            latest_only=True, require_addressed=require_addressed)), None)

    def list_operations(self, application_id: str | None = None, *, statuses: Iterable[str] | None = None,
                        actions: Iterable[str] | None = None, release_digest: str | None = None,
                        latest_only: bool = False, require_addressed: bool = False) -> tuple[ApplicationOperation, ...]:
        values, _ = self._observe_operations(application_id, statuses=statuses, actions=actions,
                                             release_digest=release_digest, latest_only=latest_only,
                                             require_addressed=require_addressed)
        return values

    def list_latest_operations_for_ids(
        self, application_ids: Iterable[str], *, require_addressed: bool = False,
    ) -> tuple[ApplicationOperation, ...]:
        requested = tuple(sorted(set(application_ids)))
        if not requested:
            return ()
        values, _ = self._observe_operations(None, latest_only=True, application_ids=requested,
                                             require_addressed=require_addressed)
        return values

    def recent_operations(self, application_id: str, *, limit: int,
                          require_addressed: bool = False) -> tuple[tuple[ApplicationOperation, ...], int]:
        if not application_id or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("A recent operation page requires one Application and a bounded limit")
        return self._observe_operations(application_id, recent_limit=limit, require_addressed=require_addressed)

    def _observe_operations(
        self, application_id: str | None, *, statuses: Iterable[str] | None = None,
        actions: Iterable[str] | None = None, release_digest: str | None = None,
        latest_only: bool = False, require_addressed: bool = False, recent_limit: int | None = None,
        application_ids: tuple[str, ...] | None = None,
    ) -> tuple[tuple[ApplicationOperation, ...], int]:
        from .registry_navigation import NavigationProjectionUnavailable, record_application_inventory_fallback
        from .registry_operations import operation_summary_payload

        statuses = frozenset(statuses) if statuses is not None else None
        actions = frozenset(actions) if actions is not None else None
        navigation = self._navigation_projection()
        query = {"statuses": tuple(sorted(statuses)) if statuses is not None else None,
                 "actions": tuple(sorted(actions)) if actions is not None else None,
                 "release_digest": release_digest, "latest_only": latest_only, "recent_limit": recent_limit}
        wanted = frozenset(application_ids) if application_ids is not None else None
        if application_ids is not None:
            query["application_ids"] = application_ids
        cut = navigation.operation_record_candidates(application_id, **query)
        if cut is not None:
            def matches(value: ApplicationOperation) -> bool:
                return ((application_id is None or value.application_id == application_id)
                        and (wanted is None or value.application_id in wanted)
                        and (statuses is None or value.status in statuses)
                        and (actions is None or value.plan.get("action") in actions)
                        and (release_digest is None or value.plan.get("release_digest") == release_digest))

            records = []
            try:
                for summary in cut.summaries:
                    observed = self.get_operation(summary["operation_id"])
                    if not matches(observed) or operation_summary_payload(observed.to_dict()) != summary:
                        raise NavigationProjectionUnavailable("operation_source_changed")
                    records.append(observed)
                for reference in cut.pending:
                    try:
                        observed = self.get_operation(reference.operation_id)
                    except FileNotFoundError:
                        if reference.previously_indexed:
                            raise NavigationProjectionUnavailable("operation_source_unavailable")
                        continue  # Before-effect intent is not an accepted operation.
                    if observed.application_id != reference.application_id:
                        raise NavigationProjectionUnavailable("operation_source_changed")
                    if matches(observed):
                        records.append(observed)
            except (OSError, ApplicationStoreError, ValueError, KeyError, TypeError) as exc:
                raise NavigationProjectionUnavailable("operation_source_unavailable") from exc
            if navigation.operation_record_candidates(application_id, **query) != cut:
                raise NavigationProjectionUnavailable("operation_membership_changed")
            if recent_limit is not None:
                assert cut.indexed_total is not None
                total = len(records) + cut.indexed_total - len(cut.summaries)
                ordered = sorted(records, key=lambda item: (item.updated_at, item.operation_id), reverse=True)
                return tuple(ordered[:recent_limit]), total
            ordered = sorted(records, key=lambda item: (item.created_at, item.operation_id), reverse=True)
            if latest_only:
                latest: dict[str, ApplicationOperation] = {}
                for value in ordered:
                    latest.setdefault(value.application_id, value)
                ordered = list(latest.values())
            return tuple(ordered), len(ordered)
        if require_addressed:
            raise NavigationProjectionUnavailable("operation_profile_unprepared")
        # Explicit compatibility/standalone bootstrap. The prepared owner
        # relation serves both latest and filtered record reads without this
        # old collection walk or its stat-bound per-operation summary cache.
        record_application_inventory_fallback(self.state_dir, "addressed_operation")
        values = sorted((value for value in self._operation_summaries()
            if (application_id is None or value['application_id'] == application_id)
            and (wanted is None or value['application_id'] in wanted)
            and (statuses is None or value['status'] in statuses)
            and (actions is None or value.get('action') in actions)
            and (release_digest is None or value.get('release_digest') == release_digest)),
            key=lambda item: (item['created_at'], item['operation_id']), reverse=True)
        if latest_only:
            latest = {}
            for value in values:
                latest.setdefault(value['application_id'], value)
            values = list(latest.values())
        records = tuple(self._operation_view(value['operation_id']) for value in values)
        if recent_limit is not None:
            records = tuple(sorted(records, key=lambda item: (item.updated_at, item.operation_id), reverse=True))
            return records[:recent_limit], len(records)
        return records, len(records)

    def _operation_view(self, operation_id: str) -> ApplicationOperation:
        # Expand only the records selected by scalar predicates. Execution's
        # get_operation still bypasses both disposable read caches.
        path = self._current_path('operations', operation_id)
        stat = path.stat()
        key = (str(path), int(stat.st_mtime_ns), int(stat.st_ctime_ns), int(stat.st_size))
        with _OPERATION_VIEW_CACHE_LOCK:
            value = _OPERATION_VIEW_CACHE.get(key)
        if value is None:
            value = self.get_operation(operation_id)
            with _OPERATION_VIEW_CACHE_LOCK:
                _OPERATION_VIEW_CACHE[key] = value
                while len(_OPERATION_VIEW_CACHE) > _OPERATION_VIEW_CACHE_LIMIT or sum(
                    entry[3] for entry in _OPERATION_VIEW_CACHE) > _OPERATION_VIEW_CACHE_BYTES:
                    _OPERATION_VIEW_CACHE.popitem(last=False)
        return copy.deepcopy(value)

    def _operation_summaries(self):
        from .read_cache import stat_bound_projection
        from .registry_operations import operation_summary_payload
        for path in (self.root / "operations").glob("*/current.json"):
            def project():
                return operation_summary_payload(_read(path))
            value = stat_bound_projection(path, self.root / 'operation-summary-cache' / f'{path.parent.name}.json', project)
            if value.get('status') == 'failed' and 'release_digest' not in value:
                # Upgrade only legacy failure summaries, retaining the cheap
                # inventory cache instead of re-reading every execution plan.
                value = stat_bound_projection(path, self.root / 'operation-summary-cache' / f'{path.parent.name}.release-v2.json', project)
            yield value

    def observe_navigation_operation_sources(
        self, prepared: Mapping[str, PreparedOperationSource],
    ) -> Iterator[OperationSource]:
        """Read exact native operation records and validate changed sources."""
        from .registry_operations import operation_summary_payload
        from .registry_owner_operations import observe_operation_source

        def validate(path: Path, content: bytes) -> dict[str, Any]:
            value = ApplicationOperation.from_mapping(json.loads(content.decode("utf-8")))
            if path.parent.name != _key(value.operation_id):
                raise ApplicationStoreError("ApplicationOperation path identity mismatch")
            return operation_summary_payload(value.to_dict())

        by_path = {_key(operation_id): source for operation_id, source in prepared.items()}
        for path in (self.root / "operations").glob("*/current.json"):
            yield observe_operation_source(path, by_path.get(path.parent.name), validate)

    def latest_operation_summaries(
        self, application_id: str | None = None, *, application_ids: Iterable[str] | None = None,
        require_addressed: bool = False,
    ) -> tuple[dict[str, Any], ...]:
        """Current per-Application status without copying historical execution plans."""
        from .registry_navigation import NavigationProjectionUnavailable, record_application_inventory_fallback
        from .registry_operations import operation_summary_payload

        if application_id is not None and application_ids is not None:
            raise ValueError("choose one operation summary scope")
        requested = (application_id,) if application_id is not None else (
            tuple(sorted(set(application_ids))) if application_ids is not None else None
        )
        if requested == ():
            return ()
        indexed = self._navigation_projection().operation_candidates(requested)
        latest: dict[str, dict[str, Any]] = {}
        wanted = frozenset(requested) if requested is not None else None

        def observe(value):
            if wanted is not None and value["application_id"] not in wanted:
                return
            prior = latest.get(value['application_id'])
            if (prior is None or (value['created_at'], value['operation_id']) > (prior['created_at'], prior['operation_id'])
                    or (value["operation_id"] == prior["operation_id"] and int(value["revision"]) >= int(prior["revision"]))):
                latest[value['application_id']] = value
        if indexed is None:
            if require_addressed:
                raise NavigationProjectionUnavailable("operation_profile_unprepared")
            record_application_inventory_fallback(self.state_dir, "operation")
            for value in self._operation_summaries():
                observe(value)
        else:
            for value in indexed.summaries:
                observe(value)
            # A pending projection must not hide a durably committed
            # operation or report a stale running status after worker exit.
            # Read only its exact owner record, not all historical plans.
            unavailable = []
            for reference in indexed.pending:
                try:
                    operation = self.get_operation(reference.operation_id)
                except FileNotFoundError:
                    if reference.indexed_created_at is not None:
                        unavailable.append(reference)
                    continue
                if operation.application_id != reference.application_id:
                    raise ApplicationStoreError("ApplicationOperation identity mismatch")
                observe(operation_summary_payload(operation.to_dict()))
            for reference in unavailable:
                current = latest.get(reference.application_id)
                if current is None or (reference.indexed_created_at, reference.operation_id) >= (
                    current["created_at"], current["operation_id"],
                ):
                    raise NavigationProjectionUnavailable("operation_source_unavailable")
        return tuple({k:v for k,v in value.items() if k != 'action'}
            for value in sorted(latest.values(), key=lambda item: (item['created_at'], item['operation_id']), reverse=True))

    def _settle_committed_operation_receipts_unlocked(self, value: ApplicationOperation) -> None:
        self._append_operation_payload_event_unlocked(value.to_dict(), committed_operation=True)
        index_path = self._records_dir / "idempotency" / f"{_key(value.idempotency_key)}.json"
        if index_path.is_file():
            index = _read(index_path)
            if index.get("pending") is True and index.get("operation_id") == value.operation_id:
                del index["pending"]
                atomic_write_json(index_path, index)

    def record_development_progress(self, operation: Mapping[str, Any]) -> dict[str, Any]:
        from .development_journal import development_progress
        value = development_progress(operation)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            return self._append_operation_payload_event_unlocked(value)

    def record_auto_update_progress(self, run_id, *, subnet_ref, webspace_id, status):
        """Record Core's batch independently of any child Application plan."""
        cursor = self.root / "auto_update_runs" / _key(run_id) / "observation.json"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            previous = _read(cursor) if cursor.is_file() else {}
            revision = previous.get("revision", 0)
            # Repair a journal append whose cursor write was interrupted.
            while True:
                index = self.root / "operation_event_index" / (_key(f"{run_id}:{revision + 1}") + ".json")
                if not index.is_file():
                    break
                seq = int(_read(index)["sequence"])
                previous = _read(self.root / "operation_events" / f"{seq:020d}.json")["operation"]
                revision = previous["revision"]
            if previous.get("status") == status:
                return
            from adaos.domain.application import utc_now
            now = utc_now()
            value = {"schema": "adaos.core.operation_progress.v1", "operation_id": run_id, "application_id": None,
                     "kind": "automatic_update_run", "status": status, "revision": revision + 1,
                     "subnet_ref": subnet_ref, "webspace_id": webspace_id,
                     "created_at": previous.get("created_at", now), "updated_at": now}
            self._append_operation_payload_event_unlocked(value)
            atomic_write_json(cursor, value)

    def _checkpoint_operation_event_unlocked(self, event: Mapping[str, Any]) -> None:
        identity = _key(f"{event['operation_id']}:{event['operation_revision']}")
        sequence = event["sequence"]
        atomic_write_json(self._records_dir / "operation_event_index" / f"{identity}.json",
                          {"schema": "adaos.application.operation_event_index.v1", "sequence": sequence})
        atomic_write_json(self._records_dir / "operation_events" / "sequence.json",
                          {"schema": "adaos.application.operation_event_sequence.v1", "sequence": sequence})

    def _append_operation_payload_event_unlocked(self, value: Mapping[str, Any], *,
                                                 committed_operation: bool = False) -> dict[str, Any]:
        identity = _key(f"{value['operation_id']}:{value['revision']}")
        events = self._records_dir / "operation_events"
        index_path = self._records_dir / "operation_event_index" / f"{identity}.json"
        event_identity = identity
        if index_path.is_file():
            retained_sequence = int(_read(index_path)["sequence"])
            existing = _read(events / f"{retained_sequence:020d}.json")
            retained = existing.get("operation") or {}
            if (value.get("schema") == "adaos.application.development_operation.v1"
                    and retained.get("schema") == value["schema"] and value.get("operation_digest")
                    and retained.get("operation_digest") == value["operation_digest"]):
                # The exact owner record may acquire new optional projection fields after an upgrade.
                return existing
            if retained == value:
                return existing
            if (not committed_operation or retained.get("schema") != value.get("schema")
                    or retained.get("operation_id") != value["operation_id"]
                    or retained.get("revision") != value["revision"]):
                raise ApplicationStoreError('Application journal revision names different progress')
            # Older writers could publish before committing the owner record.
            # Keep their issued cursor and publish the exact committed revision.
            event_identity = _key(f"{identity}:{canonical_payload_digest(value)}")
        sequence_path = events / "sequence.json"
        sequence = int(_read(sequence_path).get("sequence") or 0) + 1 if sequence_path.is_file() else 1
        while (path := events / f"{sequence:020d}.json").is_file():
            # A writer can exit after the immutable event and before its checkpoint.
            event = _read(path)
            if event.get("sequence") != sequence or event.get("schema") != "adaos.application.operation_event.v1":
                raise ApplicationStoreError("Application operation event sequence conflict")
            self._checkpoint_operation_event_unlocked(event)
            if event.get("operation") == value:
                return event
            sequence += 1
        event = {
            "schema": "adaos.application.operation_event.v1",
            "sequence": sequence,
            "event_id": f"appopevent.{event_identity}",
            "application_id": value['application_id'],
            "operation_id": value['operation_id'],
            "operation_revision": value['revision'],
            "status": value['status'],
            "occurred_at": value['updated_at'],
            "operation": dict(value),
        }
        event_path = events / f"{sequence:020d}.json"
        if event_path.exists():
            raise ApplicationStoreError("Application operation event sequence conflict")
        atomic_write_json(event_path, event)
        self._checkpoint_operation_event_unlocked(event)
        return event

    def list_operation_events(
        self,
        *,
        application_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
        tail: bool = False,
    ) -> tuple[tuple[dict[str, Any], ...], str | None]:
        if tail and cursor is not None:
            raise ApplicationStoreError('Tail observation starts without a cursor; resume with ordinary polling')
        after = _decode_event_cursor(cursor)
        size = max(1, min(int(limit), 200))
        parent = self.root / "operation_events"
        selected: list[dict[str, Any]] = []
        if parent.is_dir():
            for path in sorted(parent.glob("[0-9]*.json"), reverse=tail):
                event = _read(path)
                sequence = int(event.get("sequence") or 0)
                if sequence <= after:
                    continue
                if application_id is not None and event.get("application_id") != application_id:
                    continue
                selected.append(event)
                if len(selected) > size:
                    break
        page = selected[:size]
        if tail:
            page.reverse()  # Same chronological event/page ABI, starting near HEAD.
        next_cursor = _encode_event_cursor(int(page[-1]["sequence"])) if page else cursor
        return tuple(page), next_cursor

    def put_operation(self, value: ApplicationOperation) -> ApplicationOperation:
        index_path = self.root / "idempotency" / f"{_key(value.idempotency_key)}.json"
        path = self._current_path("operations", value.operation_id)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if index_path.is_file():
                index = _read(index_path)
                try:
                    existing = self.get_operation(str(index.get("operation_id") or ""))
                except FileNotFoundError:
                    if index.get("pending") is not True:
                        raise
                else:
                    if existing.plan_digest != value.plan_digest or existing.application_id != value.application_id:
                        raise ApplicationStoreError("idempotency key already names another Application plan")
                    if index.get("pending") is True:
                        self._settle_committed_operation_receipts_unlocked(existing)
                    return existing
            index = {"schema": "adaos.application.idempotency.v1", "idempotency_key": value.idempotency_key,
                     "operation_id": value.operation_id, "plan_digest": value.plan_digest}
            if path.is_file():
                existing = self.get_operation(value.operation_id)
                if existing != value:
                    raise ApplicationStoreError("ApplicationOperation identity conflict")
                self._settle_committed_operation_receipts_unlocked(existing)
                atomic_write_json(index_path, index)
                return existing
            projection = self._navigation_projection()
            intent = projection.begin_operation(value)
            atomic_write_json(index_path, {**index, "pending": True})
            source_digest = atomic_write_json(path, value.to_dict(), content_digest=True)
            self._settle_committed_operation_receipts_unlocked(value)
            projection.finish_operation(intent, value, source_bytes_digest=source_digest)
            return value

    def save_operation(self, value: ApplicationOperation, *, expected_revision: int) -> ApplicationOperation:
        path = self._current_path("operations", value.operation_id)
        with mutation_lock(self.lock_path, timeout_s=30.0):
            current = ApplicationOperation.from_mapping(_read(path)) if path.is_file() else None
            observed = current.revision if current is not None else 0
            if expected_revision != observed:
                raise ApplicationRevisionConflict(expected=expected_revision, observed=observed)
            if value.revision != observed + 1:
                raise ApplicationStoreError("record revision must advance by exactly one")
            if current is not None and (
                current.application_id != value.application_id or current.created_at != value.created_at
            ):
                raise ApplicationStoreError("ApplicationOperation identity and creation time are immutable")
            projection = self._navigation_projection()
            if current is not None:
                self._settle_committed_operation_receipts_unlocked(current)
            intent = projection.begin_operation(value)
            source_digest = atomic_write_json(path, value.to_dict(), content_digest=True)
            self._settle_committed_operation_receipts_unlocked(value)
            projection.finish_operation(intent, value, source_bytes_digest=source_digest)
            return value

    def get_grant(self, grant_id: str) -> TrialAccessGrant:
        path = self._current_path("trial_access_grants", grant_id)
        if not path.is_file():
            raise FileNotFoundError(f"TrialAccessGrant not found: {grant_id}")
        value = TrialAccessGrant.from_mapping(_read(path))
        if value.grant_id != grant_id:
            raise ApplicationStoreError("TrialAccessGrant path identity mismatch")
        return value

    def list_grants(self, application_id: str | None = None) -> tuple[TrialAccessGrant, ...]:
        values = self._list_current("trial_access_grants", TrialAccessGrant.from_mapping)
        if application_id is not None:
            values = tuple(item for item in values if item.application_id == application_id)
        return tuple(sorted(values, key=lambda item: (item.issued_at, item.grant_id), reverse=True))

    def save_grant(self, value: TrialAccessGrant, *, expected_revision: int) -> TrialAccessGrant:
        self.get_application(value.application_id)
        return self._save_revisioned("trial_access_grants", value.grant_id, value, expected_revision=expected_revision, loader=TrialAccessGrant.from_mapping)

    def get_application_access_grant(self, grant_id: str) -> ApplicationAccessGrant:
        return self._read_application_access_grant(grant_id)

    def _read_application_access_grant(
        self, grant_id: str, *, source_digests: dict[Path, str] | None = None,
    ) -> ApplicationAccessGrant:
        path = self._current_path("application_access_grants", grant_id)
        value = ApplicationAccessGrant.from_mapping(
            _read(path, missing_message=f"ApplicationAccessGrant not found: {grant_id}", source_digests=source_digests),
        )
        if value.grant_id != grant_id:
            raise ApplicationStoreError("ApplicationAccessGrant path identity mismatch")
        return value

    def list_application_access_grants(
        self,
        application_id: str | None = None,
        *,
        subject_ref: str | None = None,
        subject_refs: tuple[str, ...] | None = None,
        require_addressed: bool = False,
    ) -> tuple[ApplicationAccessGrant, ...]:
        from .registry_navigation import NavigationProjectionUnavailable, record_application_inventory_fallback

        if subject_ref is not None and subject_refs is not None:
            raise ValueError("choose a single grant subject or a subject set")
        if application_id is not None:
            addressed = self.addressed_application_access_grants(application_id, subject_ref, subject_refs=subject_refs)
            if addressed is not None:
                return addressed
        if require_addressed:
            raise NavigationProjectionUnavailable("access_grant_index_unprepared")
        if application_id is not None:
            record_application_inventory_fallback(self.state_dir, "access_grant")
        values = self._list_current("application_access_grants", ApplicationAccessGrant.from_mapping)
        if application_id is not None:
            values = tuple(item for item in values if item.application_id == application_id)
        if subject_ref is not None:
            values = tuple(item for item in values if item.subject_ref == subject_ref)
        if subject_refs is not None:
            selected = frozenset(subject_refs)
            values = tuple(item for item in values if item.subject_ref in selected)
        return tuple(sorted(values, key=lambda item: (item.updated_at, item.grant_id), reverse=True))

    @observe_read("application.access_grant_scope")
    def addressed_application_access_grants(
        self, application_id: str, subject_ref: str | None = None, *, subject_refs: tuple[str, ...] | None = None,
    ) -> tuple[ApplicationAccessGrant, ...] | None:
        """Hydrate the relevant current owner records between two addressed cuts.

        None is the explicit unprepared compatibility state. A dirty or
        changed prepared view fails closed rather than scanning unrelated
        files or returning a previous grant decision.
        """
        if subject_ref is not None:
            if subject_refs is not None:
                raise ValueError("choose a single grant subject or a subject set")
            subject_refs = (subject_ref,)
        return self._navigation_projection().observe_verified_access_grants(
            application_id, subject_refs, self._verified_application_access_grants,
        )

    def _verified_application_access_grants(
        self, references: tuple[AccessGrantReference, ...],
    ) -> tuple[ApplicationAccessGrant, ...]:
        from .registry_grants import AccessGrantReference
        from .registry_navigation import NavigationProjectionUnavailable

        try:
            grants = tuple(self.get_application_access_grant(item.grant_id) for item in references)
        except (FileNotFoundError, ApplicationStoreError, ValueError) as exc:
            raise NavigationProjectionUnavailable("access_grant_source_unavailable") from exc
        if tuple(AccessGrantReference.from_grant(grant) for grant in grants) != references:
            raise NavigationProjectionUnavailable("access_grant_source_changed")
        return tuple(sorted(grants, key=lambda item: (item.updated_at, item.grant_id), reverse=True))

    def addressed_application_access_grants_by_application(
        self, application_ids: tuple[str, ...], subject_refs: tuple[str, ...],
    ) -> dict[str, tuple[ApplicationAccessGrant, ...]]:
        """Resolve each verified owner group between the same two scoped reads."""
        from .registry_navigation import NavigationProjectionUnavailable

        navigation = self._navigation_projection()
        references = navigation.access_grant_references_by_application(application_ids, subject_refs)
        grants = {}
        for application_id, expected in references.items():
            try:
                grants[application_id] = self._verified_application_access_grants(expected)
            except NavigationProjectionUnavailable:
                continue
        current = navigation.access_grant_references_by_application(tuple(grants), subject_refs)
        return {application_id: rows for application_id, rows in grants.items()
                if current.get(application_id) == references[application_id]}

    def save_application_access_grant(
        self,
        value: ApplicationAccessGrant,
        *,
        expected_revision: int,
    ) -> ApplicationAccessGrant:
        from adaos.services.application_launcher_events import publish_application_launcher_access_changed

        self.get_application(value.application_id)
        saved = self._save_revisioned(
            "application_access_grants",
            value.grant_id,
            value,
            expected_revision=expected_revision,
            loader=ApplicationAccessGrant.from_mapping,
        )
        publish_application_launcher_access_changed(saved.subject_ref)
        return saved

    def append_application_access_audit(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.append_application_access_audits((payload,))[0]

    def append_application_access_audits(
        self,
        payloads: Iterable[Mapping[str, Any]],
    ) -> tuple[dict[str, Any], ...]:
        """Append a bounded audit batch under one sequence lock.

        Authorization is evaluated before this persistence step. Grouping a
        first-paint burst only removes repeated lock and sequence-file churn;
        every policy decision remains an individual immutable event.
        """

        pending = tuple(dict(item) for item in payloads)
        if not pending:
            return ()
        for payload in pending:
            application_id = str(payload.get("application_id") or "").strip()
            subject_ref = str(payload.get("subject_ref") or "").strip()
            if not application_id or not subject_ref:
                raise ApplicationStoreError(
                    "Application access audit requires application_id and subject_ref"
                )

        events: list[dict[str, Any]] = []
        with mutation_lock(self.lock_path, timeout_s=30.0):
            parent = self.root / "application_access_audit"
            sequence_path = parent / "sequence.json"
            try:
                sequence = (
                    int(_read(sequence_path).get("sequence") or 0) + 1
                    if sequence_path.is_file()
                    else 1
                )
            except ApplicationStoreError:
                sequence = 1
            for payload in pending:
                while (parent / f"{sequence:020d}.json").exists():
                    sequence += 1
                application_id = str(payload.get("application_id") or "").strip()
                subject_ref = str(payload.get("subject_ref") or "").strip()
                event_action = str(
                    payload.get("action") or payload.get("decision") or "access"
                ).strip()
                event = {
                    "schema": "adaos.application.access_audit.v1",
                    "sequence": sequence,
                    "event_id": f"appaccess.{_key(f'{sequence}:{application_id}:{subject_ref}:{event_action}')}",
                    **payload,
                }
                atomic_write_json(parent / f"{sequence:020d}.json", event)
                events.append(event)
                sequence += 1
            _write_derived_sequence_cache(sequence_path, sequence - 1)
        return tuple(events)

    def list_application_access_audit(
        self,
        application_id: str | None = None,
        *,
        subject_ref: str | None = None,
        limit: int = 200,
    ) -> tuple[dict[str, Any], ...]:
        from .access_audit_index import AccessAuditIndexError, select_access_audit

        try:
            return select_access_audit(self.root, read=_read, application_id=application_id,
                                       subject_ref=subject_ref, limit=limit)
        except AccessAuditIndexError as exc:
            raise ApplicationStoreError(str(exc)) from exc

    def get_trial_redemption(self, redemption_id: str) -> dict[str, Any]:
        path = self.root / "trial_access_redemptions" / f"{_key(redemption_id)}.json"
        if not path.is_file():
            raise FileNotFoundError(f"Trial access redemption not found: {redemption_id}")
        payload = _read(path)
        if (
            payload.get("schema") != "adaos.application.trial_access_redemption.v1"
            or payload.get("redemption_id") != redemption_id
        ):
            raise ApplicationStoreError("Trial access redemption path identity mismatch")
        return payload

    def put_release_link_redemption(self, redemption_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        path = self.root / "trial_access_redemptions" / f"{_key(redemption_id)}.json"
        record = {
            **dict(payload),
            "schema": "adaos.application.trial_access_redemption.v1",
            "redemption_id": redemption_id,
        }
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if path.is_file():
                existing = self.get_trial_redemption(redemption_id)
                if existing != record:
                    raise ApplicationStoreError("release-link redemption identity is already bound")
                return existing
            atomic_write_json(path, record)
        return record

    def get_release_link_stage(self, application_id: str, release_digest: str) -> str | None:
        path = self.root / "release_link_stages" / _key(application_id) / f"{_key(release_digest)}.json"
        if not path.is_file():
            return None
        record = _read(path)
        if record.get("application_id") != application_id or record.get("release_digest") != release_digest:
            raise ApplicationStoreError("release-link stage identity mismatch")
        stage = record.get("stage")
        return stage if stage in ("beta", "stable") else None

    def record_release_link_stage(self, application_id: str, release_digest: str, stage: str) -> None:
        if stage not in {"beta", "stable"}:
            raise ApplicationStoreError("release-link stage is invalid")
        path = self.root / "release_link_stages" / _key(application_id) / f"{_key(release_digest)}.json"
        with mutation_lock(self.lock_path, timeout_s=30.0):
            previous = self.get_release_link_stage(application_id, release_digest)
            # An older invitation for identical bytes cannot undo Stable acceptance.
            if previous != "stable" and stage != previous:
                atomic_write_json(path, {
                    "application_id": application_id, "release_digest": release_digest, "stage": stage,
                })

    def put_snapshot_receipt(self, snapshot_ref: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        path = self.root / "snapshots" / f"{_key(snapshot_ref)}.json"
        record = {
            "schema": "adaos.application.snapshot_receipt.v1",
            **dict(payload),
            "receipt_ref": snapshot_ref,
        }
        with mutation_lock(self.lock_path, timeout_s=30.0):
            if path.is_file():
                existing = _read(path)
                if existing == record or _same_restore_outcome(existing, record):
                    return existing
                raise ApplicationStoreError("immutable snapshot receipt conflict")
            if not path.is_file():
                atomic_write_json(path, record)
        return record


__all__ = [
    "ApplicationChannelConflict",
    "ApplicationRevisionConflict",
    "ApplicationStore",
    "ApplicationStoreError",
]
