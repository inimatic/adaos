"""One local Application channel; read leases span actual tool execution.

SQLite rollback-journal locks allow concurrent readers and fence channel writes
across processes. A caller timeout does not release the executing thread's lease.
"""

from __future__ import annotations

from contextlib import contextmanager, closing
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING, Callable, Iterator, Mapping, Sequence

from adaos.domain.application import (
    RuntimeSelection, SelectedRuntimeEdition, SELECTED_RUNTIME_EDITION_SCHEMA, utc_now,
)
from adaos.domain.application_access import canonical_payload_digest

if TYPE_CHECKING:
    from .registry_runtime_channel_sources import RuntimeChannelCatalogPreparation


class RuntimeChannelConflict(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class RuntimePlacementReceipt:
    """The selection and incarnation just committed by the channel owner."""

    selection: RuntimeSelection
    generation: int


RUNTIME_TRANSITION_PENDING_MESSAGE = "Application transition requires completion or recovery; runtime is fenced"


class RuntimeTransitionPending(RuntimeChannelConflict):
    def __init__(self, application_id: str, operation_ids: Sequence[str]):
        super().__init__(RUNTIME_TRANSITION_PENDING_MESSAGE)
        self.application_id = application_id
        self.operation_ids = tuple(operation_ids)


def same_runtime_selections(left, right) -> bool:
    """Placement order is not authority; every identity/revision still is."""
    key = lambda item: item.webspace_id
    return sorted(left, key=key) == sorted(right, key=key)


def decode_runtime_target(value: Mapping) -> RuntimeSelection | SelectedRuntimeEdition:
    """A transition target is either a real placement or a logical edition."""
    if value.get("schema") == SELECTED_RUNTIME_EDITION_SCHEMA:
        return SelectedRuntimeEdition.from_mapping(value)
    return RuntimeSelection.from_mapping(value)


RUNTIME_CHANNEL_SCHEMA = "adaos.application.runtime_channel.v1"
# Old placement-only readers reject this native format instead of mistaking
# an independently selected edition for an empty retired channel.
UNPLACED_RUNTIME_CHANNEL_SCHEMA = "adaos.application.runtime_channel.v2"


@dataclass(frozen=True, slots=True)
class RuntimeChannelSnapshot:
    """One native owner cut: logical edition plus actual room placements."""

    application_id: str
    edition_revision: int
    selected_edition: SelectedRuntimeEdition | None
    placements: tuple[RuntimeSelection, ...]
    placements_revision: int
    legacy: bool = False
    # Active room incarnations in the existing owner document. The complete
    # placement-set revision remains the lifecycle/first-attachment fence.
    # None denotes an older document (or a reconstructed whole-cut review).
    placement_generations: tuple[tuple[str, int], ...] | None = None

    def __post_init__(self) -> None:
        edition = self.selected_edition
        rooms = {item.webspace_id for item in self.placements}
        if (type(self.edition_revision) is not int or self.edition_revision < 0
                or type(self.placements_revision) is not int or self.placements_revision < 0
                or (self.placements and self.placements_revision < 1)
                or (edition is not None and (edition.application_id != self.application_id
                                             or edition.revision != self.edition_revision))
                or (edition is None and self.placements)
                or len(rooms) != len(self.placements)
                or any(edition is None or not edition.matches(item) for item in self.placements)):
            raise RuntimeChannelConflict("Conflicting Application channels require explicit reconciliation")
        generations = self.placement_generations
        if generations is None:
            # Observe the migration cut, not invented earlier room history.
            # A read of an older native document does not write it back.
            generations = tuple((room, self.placements_revision) for room in rooms)
        try:
            stamps = dict(generations)
            if (len(stamps) != len(generations) or set(stamps) != rooms
                    or any(type(stamp) is not int or not 1 <= stamp <= self.placements_revision
                           for stamp in stamps.values())):
                raise ValueError("Invalid active room generations")
        except (TypeError, ValueError) as exc:
            raise RuntimeChannelConflict("Application placement generations are inconsistent") from exc
        object.__setattr__(self, "placement_generations", tuple(sorted(stamps.items())))

    @classmethod
    def from_legacy(cls, application_id: str, placements: Sequence[RuntimeSelection]) -> RuntimeChannelSnapshot:
        values = tuple(placements)
        # Revision 1 is the migration observation, not an invented history of
        # selection changes. Placement revisions retain their actual meaning.
        edition = (SelectedRuntimeEdition.from_selection(
            max(values, key=lambda item: (datetime.fromisoformat(item.updated_at.replace("Z", "+00:00")),
                                          item.webspace_id)),
            revision=1,
        ) if values else None)
        return cls(application_id, 1 if edition else 0, edition, values, 1 if values else 0, legacy=True)

    def placement(self, webspace_id: str) -> RuntimeSelection | None:
        return next((item for item in self.placements if item.webspace_id == webspace_id), None)

    def placement_generation(self, webspace_id: str) -> int | None:
        return next((stamp for room, stamp in self.placement_generations if room == webspace_id), None)

    def observation_digest(self) -> str:
        """Retain the edition and placement cuts, including an empty set."""
        return canonical_payload_digest({
            "application_id": self.application_id,
            "edition_revision": self.edition_revision,
            "selected_edition": self.selected_edition.to_dict() if self.selected_edition else None,
            "placements_revision": self.placements_revision,
            "placements": [item.to_dict() for item in sorted(self.placements, key=lambda item: item.webspace_id)],
        })

    def review_payload(self) -> dict:
        """Compact exact source witness for owner-reviewed plans and journals."""
        return {
            "schema": "adaos.application.runtime_channel_cut.v1",
            "application_id": self.application_id,
            "edition_revision": self.edition_revision,
            "selected_edition": self.selected_edition.to_dict() if self.selected_edition else None,
            "placements_revision": self.placements_revision,
            "observation_digest": self.observation_digest(),
        }

    @classmethod
    def from_review(cls, application_id: str, placements: Sequence[RuntimeSelection],
                    review: Mapping) -> RuntimeChannelSnapshot:
        try:
            raw_edition = review["selected_edition"]
            edition = SelectedRuntimeEdition.from_mapping(raw_edition) if raw_edition is not None else None
            snapshot = cls(application_id, review["edition_revision"], edition, tuple(placements),
                           review["placements_revision"])
            if snapshot.review_payload() != dict(review):
                raise RuntimeChannelConflict("Reviewed Application channel witness is inconsistent")
            return snapshot
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeChannelConflict("Reviewed Application channel witness is invalid") from exc

    def matches_review(self, placements: Sequence[RuntimeSelection], review: Mapping | None,
                       *, retained_fence: bool = False) -> bool:
        """Check a complete owner cut; old list-only journals cannot certify zero.

        A retained legacy transition fence proves that no channel writer ran
        after its old placement-only review. An unstarted legacy review
        is comparable only at the migration/initial cut, not after native
        edition or placement history. Neither form can name an independently
        selected unplaced edition; only the explicit header can do so.
        """
        if not same_runtime_selections(self.placements, placements):
            return False
        if review is not None:
            return isinstance(review, Mapping) and self.review_payload() == dict(review)
        if self.selected_edition is not None and not self.placements:
            return False
        if retained_fence:
            return True
        if placements:
            # An unstarted pre-header review is only comparable at its
            # unchanged migration cut. Native membership/edition history
            # can contain an ABA invisible to placement-only equality.
            return self.edition_revision == 1 and self.placements_revision == 1
        return not (self.edition_revision or self.placements_revision)

    def with_edition(self, target: SelectedRuntimeEdition | RuntimeSelection | None,
                     placements: Sequence[RuntimeSelection]) -> RuntimeChannelSnapshot:
        """Compute the next cut from the actual owner, never a supplied revision."""
        values = tuple(placements)
        edition = self.selected_edition
        placements_revision = self.placements_revision + int(not same_runtime_selections(values, self.placements))
        previous = {item.webspace_id: item for item in self.placements}
        previous_generations = dict(self.placement_generations)
        # Preserve only an identical still-attached room. A removed room
        # has no stamp; an identical revision-1 reattachment receives the
        # new native set revision even within the same clock second.
        generations = tuple((item.webspace_id,
            previous_generations[item.webspace_id] if previous.get(item.webspace_id) == item
            else placements_revision) for item in values)
        if target is not None and edition is not None and edition.matches(target):
            return RuntimeChannelSnapshot(self.application_id, self.edition_revision, edition, values,
                                          placements_revision, placement_generations=generations)
        if target is None and edition is None:
            return RuntimeChannelSnapshot(self.application_id, self.edition_revision, None, values,
                                          placements_revision, placement_generations=generations)
        revision = self.edition_revision + 1
        edition = (SelectedRuntimeEdition(target.application_id, target.source, target.release_digest,
                                          target.runtime_root_ref, revision, utc_now())
                   if target is not None else None)
        return RuntimeChannelSnapshot(self.application_id, revision, edition, values, placements_revision,
                                      placement_generations=generations)


@dataclass(frozen=True, slots=True)
class RuntimeChannelObservation:
    """One native read transaction over selection and persisted transition fences."""

    snapshot: RuntimeChannelSnapshot | None
    pending_transitions: tuple[dict, ...] = ()

    @property
    def transition_pending(self) -> bool:
        return bool(self.pending_transitions)


def _decode_channel_document(application_id: str, raw: str | Mapping) -> RuntimeChannelSnapshot:
    try:
        document = json.loads(raw) if isinstance(raw, str) else raw
        if (not isinstance(document, Mapping)
                or document.get("schema") not in {RUNTIME_CHANNEL_SCHEMA, UNPLACED_RUNTIME_CHANNEL_SCHEMA}
                or document.get("application_id") != application_id):
            raise RuntimeChannelConflict("Application channel identity mismatch")
        placements = document["selections"]
        if not isinstance(placements, list):
            raise RuntimeChannelConflict("Application channel placements must be an array")
        values = tuple(RuntimeSelection.from_mapping(item) for item in placements)
        header_fields = {"selected_edition", "edition_revision", "placements_revision", "placement_generations"}
        if document["schema"] == RUNTIME_CHANNEL_SCHEMA and not header_fields.intersection(document):
            return RuntimeChannelSnapshot.from_legacy(application_id, values)
        raw_edition = document["selected_edition"]
        edition = SelectedRuntimeEdition.from_mapping(raw_edition) if raw_edition is not None else None
        if (edition is not None and not values) != (document["schema"] == UNPLACED_RUNTIME_CHANNEL_SCHEMA):
            raise RuntimeChannelConflict("Application channel format does not describe its placement state")
        generations = None
        if "placement_generations" in document:
            raw_generations = document["placement_generations"]
            if not isinstance(raw_generations, dict):
                raise RuntimeChannelConflict("Application placement generations must be an object")
            generations = tuple(raw_generations.items())
        return RuntimeChannelSnapshot(application_id, document["edition_revision"], edition, values,
                                      document["placements_revision"], placement_generations=generations)
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeChannelConflict("Application channel document is invalid") from exc


_REUSABLE_CHANNEL_DOCUMENT_LENGTH = 128 * 1024
_decode_identical_channel_document = lru_cache(maxsize=16)(_decode_channel_document)


def runtime_channel_record_key(application_id: str) -> str:
    return hashlib.sha256(application_id.encode("utf-8")).hexdigest()


def is_runtime_channel_record_key(value: str) -> bool:
    return len(value) == 64 and all(char in "0123456789abcdef" for char in value)


class ApplicationRuntimeChannel:
    def __init__(self, state_dir: Path, application_id: str):
        if not application_id:
            raise ValueError("Application identity is required")
        self.application_id = application_id
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "applications/runtime_channels" / f"{runtime_channel_record_key(application_id)}.sqlite3"

    def _decode_snapshot(self, raw: str | Mapping) -> RuntimeChannelSnapshot:
        # The supplied text comes from the current native read transaction.
        # Its exact contents can reuse the immutable decoded snapshot.
        if isinstance(raw, str) and len(raw) <= _REUSABLE_CHANNEL_DOCUMENT_LENGTH:
            return _decode_identical_channel_document(self.application_id, raw)
        return _decode_channel_document(self.application_id, raw)

    def _validate(self, values: Sequence[RuntimeSelection]) -> None:
        if (any(item.application_id != self.application_id for item in values)
                or len({item.webspace_id for item in values}) != len(values)
                or len({(item.source, item.release_digest, item.runtime_root_ref) for item in values}) > 1):
            raise RuntimeChannelConflict("Conflicting Application channels require explicit reconciliation")

    def _encode(self, values: Sequence[RuntimeSelection]) -> str:
        return self._encode_snapshot(RuntimeChannelSnapshot.from_legacy(self.application_id, values))

    def _encode_snapshot(self, snapshot: RuntimeChannelSnapshot) -> str:
        if snapshot.application_id != self.application_id:
            raise RuntimeChannelConflict("Application channel identity mismatch")
        edition = snapshot.selected_edition
        schema = UNPLACED_RUNTIME_CHANNEL_SCHEMA if edition is not None and not snapshot.placements else RUNTIME_CHANNEL_SCHEMA
        return json.dumps({"schema": schema, "application_id": self.application_id,
                           "edition_revision": snapshot.edition_revision,
                           "placements_revision": snapshot.placements_revision,
                           "placement_generations": dict(snapshot.placement_generations),
                           "selected_edition": edition.to_dict() if edition is not None else None,
                           "selections": [item.to_dict() for item in snapshot.placements]}, ensure_ascii=False)

    @contextmanager
    def _connection(self, *, create: bool = True) -> Iterator[sqlite3.Connection]:
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        # Do not queue a cutover behind unbounded application work.
        address = self.path if create else self.path.absolute().as_uri() + "?mode=rw"
        connection = sqlite3.connect(address, uri=not create, timeout=0.25, isolation_level=None)
        try:
            yield connection
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise RuntimeChannelConflict("Application is executing or changing channel; retry after it is idle") from exc
            raise
        finally:
            connection.close()

    def _initialize(self, connection: sqlite3.Connection, legacy: Sequence[RuntimeSelection]) -> None:
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel'").fetchone()
        if exists:
            return
        connection.execute("BEGIN EXCLUSIVE")
        try:
            connection.execute("CREATE TABLE IF NOT EXISTS channel (id INTEGER PRIMARY KEY CHECK(id=1), document TEXT NOT NULL)")
            connection.execute("INSERT OR IGNORE INTO channel VALUES (1, ?)", (self._encode(legacy),))
            # Another initializer may have won before the exclusive lock.
            # Project the actual authority row, not the caller's legacy copy.
            actual = self._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
            self._commit_snapshot(connection, actual, write_document=False)
        except BaseException:
            connection.rollback()
            raise

    def _initialize_reviewed(self, connection: sqlite3.Connection, expected: Sequence[RuntimeSelection],
                             review: Mapping | None) -> None:
        """Initialize only from actual compatibility authority, never a plan."""
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel'").fetchone():
            return
        from .store import ApplicationStore
        legacy = ApplicationStore(self.state_dir)._legacy_application_runtime_selections(
            self.application_id, authority_only=True, require_addressed=False)
        if not RuntimeChannelSnapshot.from_legacy(self.application_id, legacy).matches_review(expected, review):
            raise RuntimeChannelConflict("Channel changed before transition; review the current release")
        self._initialize(connection, legacy)

    def _commit_snapshot(self, connection: sqlite3.Connection, snapshot: RuntimeChannelSnapshot,
                         *, write_document: bool = True,
                         placement_change: tuple[RuntimeChannelSnapshot, str] | None = None) -> None:
        """Commit the channel and its recoverable APREG update obligation.

        All callers hold the exclusive channel transaction. Transition
        start, completion or verified abort may already be staged in that
        same transaction. The addressed projection intent is durable
        *before* either becomes authoritative; the exact selection and
        recovery fence are projected from that same owner cut.
        """
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from .registry_navigation import NavigationProjectionUnavailable

        if not connection.in_transaction:
            raise RuntimeChannelConflict("Application channel commit requires its owner transaction")
        if snapshot.application_id != self.application_id:
            raise RuntimeChannelConflict("Application channel identity mismatch")
        projection = ApplicationRegistryProjection(self.state_dir).navigation
        transition_pending = bool(
            connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transitions'").fetchone()
            and self._pending_transitions(connection)
        )
        try:
            placement_webspace_id = None
            intent, descriptor = None, None
            if placement_change is not None and not transition_pending:
                prior, webspace_id = placement_change
                if prior.selected_edition == snapshot.selected_edition:
                    intent = projection.begin_placement_change(prior, webspace_id)
                    if intent is not None:
                        placement_webspace_id = webspace_id
            if intent is None:
                descriptor = projection.prepare_selection_interface(snapshot)
                intent = projection.begin_selection(snapshot, descriptor)
        except NavigationProjectionUnavailable as exc:
            raise RuntimeChannelConflict("Application registry update obligation unavailable") from exc
        if write_document:
            connection.execute("UPDATE channel SET document=? WHERE id=1", (self._encode_snapshot(snapshot),))
        connection.commit()
        projection.finish_selection(intent, snapshot, descriptor, transition_pending=transition_pending,
                                    **({"placement_webspace_id": placement_webspace_id}
                                       if placement_webspace_id is not None else {}))

    def observe_snapshot(self, *, include_pending: bool = True) -> RuntimeChannelObservation:
        """Observe the exact channel and recovery fence in the same SQLite cut."""
        try:
            with self._connection(create=False) as connection:
                connection.execute("BEGIN")
                return self._observe_transaction(connection, include_pending=include_pending)
        except sqlite3.OperationalError as exc:
            code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
            if code == sqlite3.SQLITE_CANTOPEN and not self.path.is_file():
                return RuntimeChannelObservation(None)
            raise

    def _observe_transaction(self, connection: sqlite3.Connection, *, include_pending: bool) -> RuntimeChannelObservation:
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('channel','transitions')"
        )}
        pending = self._pending_transitions(connection) if include_pending and "transitions" in tables else ()
        if "channel" not in tables:
            if pending:
                raise RuntimeChannelConflict("Application transition has no native source channel")
            return RuntimeChannelObservation(None)
        row = connection.execute("SELECT document FROM channel WHERE id=1").fetchone()
        if row is None:
            raise RuntimeChannelConflict("Application channel record is missing")
        return RuntimeChannelObservation(self._decode_snapshot(row[0]), pending)

    def reconcile_committed_projection(self, *, cancelled: Callable[[], bool] = lambda: False) -> str:
        """Settle a discovered current channel without changing its native document."""
        from adaos.services.application_launcher_events import publish_application_dashboard_changed
        from adaos.services.application_registry_projection import ApplicationRegistryProjection

        projection = ApplicationRegistryProjection(self.state_dir).navigation
        with self._connection(create=False) as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._observe_transaction(connection, include_pending=True)
            if cancelled():
                return "deferred"
            outcome = projection.runtime_channel_observation_status(current.snapshot, transition_pending=current.transition_pending)
            if outcome != "changed":
                return outcome
            assert current.snapshot is not None
            self._commit_snapshot(connection, current.snapshot, write_document=False)
            settled = projection.runtime_channel_observation_status(current.snapshot, transition_pending=current.transition_pending)
        if settled == "unchanged":
            publish_application_dashboard_changed(self.state_dir, self.application_id)
            return "reconciled"
        return "deferred"

    def read_snapshot(self) -> RuntimeChannelSnapshot | None:
        return self.observe_snapshot(include_pending=False).snapshot

    def read(self) -> tuple[RuntimeSelection, ...] | None:
        snapshot = self.read_snapshot()
        return snapshot.placements if snapshot is not None else None

    def read_edition(self) -> SelectedRuntimeEdition | None:
        snapshot = self.read_snapshot()
        return snapshot.selected_edition if snapshot is not None else None

    @classmethod
    def list_selections(cls, state_dir: Path, *, include_pending: bool = False) -> tuple[RuntimeSelection | SelectedRuntimeEdition, ...]:
        """Actual placements, optionally with typed pending target references."""
        selected, pending, _identities = cls.read_catalog_snapshot(state_dir, include_pending=include_pending)
        return (*selected, *pending)

    @classmethod
    def read_catalog_snapshot(
        cls, state_dir: Path, *, include_pending: bool = False,
        pending_application_ids: set[str] | None = None,
        channel_snapshots: dict[str, RuntimeChannelSnapshot] | None = None,
        record_keys: set[str] | None = None,
        preparation: RuntimeChannelCatalogPreparation | None = None,
    ) -> tuple[tuple[RuntimeSelection, ...], tuple[RuntimeSelection | SelectedRuntimeEdition, ...], frozenset[str]]:
        """Read selections, transition targets and empty-channel identities once.

        Each channel is read in one SQLite transaction. Optional record keys
        address the native files directly. Execution acquires its own lease.
        """
        values = []
        targets = []
        identities = set()
        if pending_application_ids is not None:
            pending_application_ids.clear()
        if channel_snapshots is not None:
            channel_snapshots.clear()
        if preparation is not None:
            from .registry_runtime_channel_sources import (
                capture_runtime_channel_source, channel_file_identity, observe_unchanged_channel_bytes,
            )

            if include_pending or pending_application_ids is None or channel_snapshots is None:
                raise ValueError("Registry channel preparation requires the current edition and transition fence")
            preparation.current_sources.clear()
            preparation.reused.clear()
            preparation.validated = 0
        # The channel root is local authority, not an untrusted path.  Resolve
        # it lexically once; resolving every SQLite file performs avoidable
        # filesystem realpath work and was visible as an owner-loop stall.
        root = (Path(state_dir) / "applications/runtime_channels").absolute()
        if record_keys is not None:
            if not all(is_runtime_channel_record_key(key) for key in record_keys):
                raise ValueError("Invalid native channel record key")
        if record_keys is None:
            paths = root.glob("*.sqlite3")
        else:
            paths = (root / f"{key}.sqlite3" for key in sorted(record_keys))
        if preparation is not None and preparation.preferred_keys:
            paths = sorted(paths, key=lambda path: path.stem not in preparation.preferred_keys)
        read_pending = include_pending or pending_application_ids is not None
        read_channel = ("""SELECT document, EXISTS(SELECT 1 FROM sqlite_master
                              WHERE type='table' AND name='transitions') FROM channel WHERE id=1"""
                        if read_pending
                        else "SELECT document, 0 FROM channel WHERE id=1")
        for path in paths:
            file_identity = None
            if preparation is not None:
                key = path.stem
                previous = preparation.prepared_sources.get(key)
                digest = None
                if previous is not None:
                    observed = preparation.observed_digests.get(key)
                    digest = "sha256:" + observed if observed is not None else observe_unchanged_channel_bytes(path)
                if previous is not None and digest == previous.content_digest:
                    snapshot = previous.snapshot
                    identity = snapshot.application_id
                    values.extend(snapshot.placements)
                    channel_snapshots[identity] = snapshot
                    identities.add(identity)
                    if previous.transition_pending:
                        pending_application_ids.add(identity)
                    preparation.current_sources[key] = previous
                    preparation.reused.add(identity)
                    continue
                file_identity = channel_file_identity(path)
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as connection:
                    connection.execute("BEGIN")
                    try:
                        row = connection.execute(read_channel).fetchone()
                    except sqlite3.OperationalError as exc:
                        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
                            raise
                        tables = {name for (name,) in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('channel','transitions')",
                        )}
                        if "channel" in tables:
                            raise
                        if read_pending and "transitions" in tables and cls._pending_transitions(connection):
                            raise RuntimeChannelConflict("Application transition has no native source channel") from exc
                        continue
                    if row is None:
                        raise RuntimeChannelConflict("Application channel record is missing")
                    try:
                        document = json.loads(row[0])
                        identity = document["application_id"]
                        if not isinstance(identity, str) or not identity:
                            raise ValueError("missing channel identity")
                    except (ValueError, KeyError, TypeError) as exc:
                        raise RuntimeChannelConflict("Application channel document is invalid") from exc
                    channel = cls(state_dir, identity)
                    if channel.path.name != path.name:
                        raise RuntimeChannelConflict("Application channel path identity mismatch")
                    snapshot = channel._decode_snapshot(document)
                    values.extend(snapshot.placements)
                    if channel_snapshots is not None:
                        channel_snapshots[identity] = snapshot
                    identities.add(identity)
                    if row[1]:
                        pending_records = cls._pending_transitions(connection)
                        if pending_records and pending_application_ids is not None:
                            # A retirement/restoration without a target still
                            # has a real transition fence for this channel.
                            pending_application_ids.add(identity)
                        for pending in pending_records if include_pending else ():
                            intent = pending.get("intent") or {}
                            raw_target = intent.get("target") or intent.get("restored_edition")
                            if raw_target is None:
                                # A retained legacy restore can name only its
                                # actual restored placements. They are pending
                                # references, never current placement facts.
                                restored = intent.get("restored") or ()
                                raw_target = restored[0] if restored else None
                            if raw_target is None:
                                continue
                            target = decode_runtime_target(raw_target)
                            if target.application_id != identity:
                                raise RuntimeChannelConflict("Transition target owner differs from its channel")
                            targets.append(target)
                    if preparation is not None:
                        preparation.validated += 1
                        observed = capture_runtime_channel_source(
                            path, file_identity, connection, snapshot, transition_pending=identity in pending_application_ids,
                        )
                        if observed is not None:
                            preparation.current_sources[key] = observed
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if (record_keys is not None and code == sqlite3.SQLITE_CANTOPEN
                        and not path.exists() and not path.is_symlink()):
                    continue
                if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise RuntimeChannelConflict("Application channel is changing; retry when it is idle") from exc
                raise
        return tuple(values), tuple(targets), frozenset(identities)

    @classmethod
    def list_application_ids(cls, state_dir: Path) -> frozenset[str]:
        """Return identities with an authoritative channel, including empty ones."""

        return cls.read_catalog_snapshot(state_dir)[2]

    def select(self, value: RuntimeSelection, *, expected_revision: int,
               legacy: Sequence[RuntimeSelection] = (), join_existing: bool = False,
               expected_edition_revision: int | None = None,
               expected_channel: Mapping | None = None,
               authorize: Callable[[], None] | None = None,
               placement_receipts: list[RuntimePlacementReceipt] | None = None) -> RuntimeSelection:
        from adaos.services.applications.store import ApplicationRevisionConflict

        with self._connection() as connection:
            self._initialize(connection, legacy)
            connection.execute("BEGIN EXCLUSIVE")
            self._assert_available(connection)
            snapshot = self._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
            values = snapshot.placements
            edition = snapshot.selected_edition
            if expected_channel is not None and snapshot.review_payload() != dict(expected_channel):
                raise RuntimeChannelConflict("Application channel changed before placement")
            if expected_edition_revision is not None and snapshot.edition_revision != expected_edition_revision:
                raise RuntimeChannelConflict("Application edition changed before placement")
            if join_existing and edition is None:
                raise RuntimeChannelConflict("Application channel was retired while opening the desktop")
            if join_existing and edition is not None and not edition.matches(value):
                raise RuntimeChannelConflict("Application edition changed before placement")
            if join_existing and not snapshot.placements and expected_edition_revision is None:
                raise RuntimeChannelConflict("Unplaced Application edition requires an exact join witness")
            current = snapshot.placement(value.webspace_id)
            observed = current.revision if current else 0
            if observed != expected_revision or value.revision != observed + 1:
                raise ApplicationRevisionConflict(expected=expected_revision, observed=observed)
            target = (value.source, value.release_digest, value.runtime_root_ref)
            if current is None and edition is not None and not edition.matches(value):
                raise RuntimeChannelConflict("Another Webspace selected this Application channel; review it before switching")
            if authorize is not None:
                # Existing store/channel writer and all exact owner fences
                # have been acquired. A delayed attachment must re-observe
                # its actor's current policy here, before any projection
                # obligation or native placement effect.
                authorize()
            projected = []
            for item in values:
                if item.webspace_id == value.webspace_id:
                    continue
                if (item.source, item.release_digest, item.runtime_root_ref) != target:
                    item = replace(item, source=value.source, release_digest=value.release_digest,
                                   runtime_root_ref=value.runtime_root_ref, revision=item.revision + 1,
                                   updated_at=value.updated_at)
                projected.append(item)
            projected.append(value)
            committed = snapshot.with_edition(value, projected)
            self._commit_snapshot(connection, committed, placement_change=(snapshot, value.webspace_id))
            if placement_receipts is not None:
                placement_receipts.append(RuntimePlacementReceipt(value, committed.placements_revision))
            return value

    def reconcile_edition(self, value: SelectedRuntimeEdition, *, expected: RuntimeChannelSnapshot
                          ) -> SelectedRuntimeEdition:
        """Commit a verified installed edition, preserving actual room membership.

        The caller owns the admitted installation effect and verifies the
        exact installation under its store lock. This is the same native
        channel and APREG transaction; it creates no data migration.
        """
        if (value.application_id != self.application_id or expected.application_id != self.application_id
                or value.source != "stable_installation" or value.runtime_root_ref != "workspace"):
            raise RuntimeChannelConflict("Application channel identity mismatch")
        with self._connection() as connection:
            self._initialize_reviewed(connection, expected.placements, expected.review_payload())
            connection.execute("BEGIN EXCLUSIVE")
            self._assert_available(connection)
            actual = self._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
            if not actual.matches_review(expected.placements, expected.review_payload()):
                raise RuntimeChannelConflict("Application channel changed before edition reconciliation")
            edition = actual.selected_edition
            if edition is None:
                raise RuntimeChannelConflict("Edition reconciliation requires an existing selected edition")
            changed = not edition.matches(value)
            if value.revision != actual.edition_revision + int(changed):
                raise RuntimeChannelConflict("Application edition revision changed before reconciliation")
            if not changed:
                connection.rollback()
                return edition
            placements = tuple(replace(item, source=value.source, release_digest=value.release_digest,
                runtime_root_ref=value.runtime_root_ref, revision=item.revision + 1,
                updated_at=value.updated_at) for item in actual.placements)
            snapshot = actual.with_edition(value, placements)
            self._commit_snapshot(connection, snapshot)
            return snapshot.selected_edition

    def retire(self, *, legacy: Sequence[RuntimeSelection] = ()) -> None:
        """Atomically fence execution and retire all Webspace selections."""

        with self._connection() as connection:
            self._initialize(connection, legacy)
            connection.execute("BEGIN EXCLUSIVE")
            self._assert_available(connection)
            actual = self._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
            self._commit_snapshot(connection, actual.with_edition(None, ()))

    def detach_placement(
        self, expected: RuntimeSelection, *, legacy: Sequence[RuntimeSelection] = (),
        expected_channel: Mapping | None = None,
    ) -> str:
        """Remove one exact actual placement, retaining the selected edition.

        Last placement removal has exactly the same owner semantics. The
        complete reviewed cut fences membership ABA; retirement is another
        effect and detachment has no data/admission side effects.
        """
        if expected.application_id != self.application_id:
            raise RuntimeChannelConflict("Placement belongs to a different Application")
        if not self.path.is_file() and not legacy:
            return "absent"
        with self._connection() as connection:
            self._initialize(connection, legacy)
            connection.execute("BEGIN EXCLUSIVE")
            self._assert_available(connection)
            snapshot = self._decode_snapshot(connection.execute("SELECT document FROM channel WHERE id=1").fetchone()[0])
            values = snapshot.placements
            current = snapshot.placement(expected.webspace_id)
            if current is None:
                connection.rollback()
                return "absent"
            if current != expected:
                raise RuntimeChannelConflict("Application placement changed before detachment")
            if expected_channel is None:
                raise RuntimeChannelConflict("Exact Application channel witness required for detachment")
            if snapshot.review_payload() != dict(expected_channel):
                raise RuntimeChannelConflict("Application placement cut changed before detachment")
            self._commit_snapshot(connection, snapshot.with_edition(
                snapshot.selected_edition, [item for item in values if item.webspace_id != expected.webspace_id]),
                placement_change=(snapshot, expected.webspace_id))
            return "detached"

    # Retain the previous internal method name without a second owner path.
    detach_redundant_placement = detach_placement

    def pending_transitions(self) -> tuple[dict, ...]:
        """Read persisted execution fences without creating channel state."""
        if not self.path.is_file():
            return ()
        with self._connection() as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='transitions'").fetchone():
                return ()
            return self._pending_transitions(connection)

    def recent_transitions(self, *, limit: int) -> tuple[list[tuple[str, dict]], int]:
        """Read a page and its count in the same native journal observation."""
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("A recent transition page requires a bounded limit")
        if not self.path.is_file():
            return [], 0
        with self._connection() as connection:
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='transitions'").fetchone():
                return [], 0
            rows = connection.execute("""SELECT operation_id,document,(SELECT COUNT(*) FROM transitions)
                FROM transitions ORDER BY coalesce(nullif(json_extract(document,'$.progress.updated_at'),''),
                    json_extract(document,'$.intent.target.updated_at'),'') DESC,operation_id DESC LIMIT ?""",
                (limit,)).fetchall()
        return [(op_id, json.loads(document)) for op_id, document, _ in rows], rows[0][2] if rows else 0

    @contextmanager
    def execution(self, runtime_root_ref: str, release_digest: str, *,
                  legacy: Sequence[RuntimeSelection] = (), unplaced_home_read: str = "",
                  expected_selection: tuple[str, int, str] | None = None,
                  expected_edition: tuple[int, str] | None = None) -> Iterator[RuntimeChannelSnapshot | None]:
        """Hold execution and expose the observed cut when the reader blocks writers."""
        strict = expected_selection is not None or expected_edition is not None
        if strict and not self.path.is_file():
            raise RuntimeChannelConflict("Admitted runtime channel is missing")
        with self._connection() as connection:
            if strict:
                if not connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel'"
                ).fetchone():
                    raise RuntimeChannelConflict("Admitted runtime channel is missing")
            else:
                self._initialize(connection, legacy)
            connection.execute("BEGIN")
            self._assert_available(connection)
            record = connection.execute("SELECT document FROM channel WHERE id=1").fetchone()
            if record is None:
                raise RuntimeChannelConflict("Application channel record is missing")
            snapshot = self._decode_snapshot(record[0])
            values = snapshot.placements
            edition = snapshot.selected_edition
            selected = bool(edition and edition.runtime_root_ref == runtime_root_ref
                            and edition.release_digest == release_digest)
            if expected_edition is not None and (edition is None or (edition.revision, edition.source) != expected_edition):
                raise RuntimeChannelConflict("Admitted runtime edition changed")
            if expected_selection is not None and not any(
                (item.webspace_id, item.revision, item.source) == expected_selection for item in values
            ):
                raise RuntimeChannelConflict("Admitted runtime selection changed")
            # A verified read of installed Home can share this lease while a
            # Trial is selected in other rooms. Pending cutovers fence both.
            home_read = (self.application_id == "web_desktop" and runtime_root_ref == "workspace"
                         and bool(unplaced_home_read and edition and edition.source == "local_trial")
                         and snapshot.placement(unplaced_home_read) is None)
            if not selected and (strict or not home_read):
                raise RuntimeChannelConflict("This Application runtime is inactive; reopen the selected channel")
            # A rollback-journal reader holds its native cut until this
            # scope exits. A WAL reader alone cannot fence a committing writer.
            can_reuse = strict and connection.execute("PRAGMA journal_mode").fetchone()[0] in {
                "delete", "truncate", "persist",
            }
            yield snapshot if can_reuse else None
            connection.rollback()

    @staticmethod
    def _pending_transitions(connection: sqlite3.Connection) -> tuple[dict, ...]:
        return tuple(record for (document,) in connection.execute(
            "SELECT document FROM transitions WHERE completed=0"
        ) if not (record := json.loads(document)).get("aborted"))

    def _assert_available(self, connection: sqlite3.Connection) -> None:
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transitions'").fetchone()
        pending = self._pending_transitions(connection) if exists else ()
        if pending:
            raise RuntimeTransitionPending(self.application_id, [item["operation_id"] for item in pending])
