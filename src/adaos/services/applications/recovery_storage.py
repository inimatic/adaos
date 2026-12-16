"""Application recovery placement, stable path identities and relocation admission.

Only the committed Application recovery root may live outside the private root.
Receipt identities keep their historical logical paths across physical moves.
SQLite read leases allow concurrent lifecycle operations and drain them before
the migration closes admission. The lease database stays outside the moved tree.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from functools import wraps
import hashlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.node_maintenance.storage import now, read, volume
from .publication_readiness import PublicationPreconditionFailed
from .recovery_history import POINT_ID, archived_document


ROLE = "application_recovery"
ADAPTER_VERSION = 1
_access = threading.local()


class ApplicationRecoveryStorage:
    def __init__(self, private_root: Path):
        self.private = Path(private_root).resolve()
        self.logical_root = self.private / "recovery/applications"
        self.state = self.private / "state/maintenance"
        self.rotation = self.state / "application-recovery-rotation"

    def _gate(self):
        from adaos.services.node_maintenance.migration import gate_paths
        return gate_paths(self.logical_root)

    def _assert_open(self, gate):
        record = read(gate, {})
        if record and record.get("status") not in {"completed", "cancelled"}:
            raise PublicationPreconditionFailed("RecoveryRelocationInProgress")

    @contextmanager
    def maintenance(self):
        gate, lock = self._gate()
        with mutation_lock(lock, timeout_s=2):
            self._assert_open(gate)
            with self.exclusive():
                yield

    def rotation_stage(self, point):
        stage = self.rotation_record(point).get("stage")
        if stage in {"quarantining", "quarantined"}:
            from .recovery_rotation import RecoveryRotation
            gate, lock = self._gate()
            with mutation_lock(lock, timeout_s=2):
                self._assert_open(gate)
                return RecoveryRotation(self.private).restore_for_use(point)
        return stage

    def rotation_record(self, point):
        if not POINT_ID.fullmatch(point):
            return {}
        return read(self.rotation / "points" / f"{point}.json", {})

    def replay_document(self, path):
        document = read(path)
        if document is not None or not path.is_relative_to(self.logical_root):
            return document
        relative = path.relative_to(self.logical_root)
        if len(relative.parts) > 1:
            saved = self.rotation_record(relative.parts[0])
            if saved.get("stage") == "purged" and saved.get("history"):
                return archived_document(self.rotation, relative, saved["history"])
        return None

    def note_transition(self, point: Path):
        if point.parent != self.logical_root:
            return
        try:
            atomic_write_json(self.state / "application-recovery-rotation/transition.json", {"observed_at": now()})
        except OSError:
            logging.getLogger(__name__).warning("Could not notify recovery rotation of a committed transition", exc_info=True)

    def _connection(self):
        self.state.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.state / "application-recovery-access.sqlite3",
                                     timeout=.25, isolation_level=None)
        try:
            if connection.execute("PRAGMA journal_mode").fetchone() != ('delete',):
                raise ValueError("Recovery admission requires rollback-journal reader locks")
            if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='access'").fetchone():
                connection.execute("CREATE TABLE access(id INTEGER PRIMARY KEY CHECK(id=1))")
                connection.execute("INSERT INTO access VALUES(1)")
            return connection
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def exclusive(self):
        """Caller holds the admission mutex until the durable migration gate exists."""
        with closing(self._connection()) as connection:
            try:
                connection.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                raise ValueError("Application recovery is in use; finish its lifecycle operation before relocation") from exc
            try:
                yield
            finally:
                connection.rollback()

    @contextmanager
    def access(self):
        active = getattr(_access, "roots", set())
        key = str(self.private)
        if key in active:
            yield
            return
        gate, lock = self._gate()
        with mutation_lock(lock, timeout_s=2):
            self._assert_open(gate)
            connection = self._connection()
            try:
                connection.execute("BEGIN")
                connection.execute("SELECT id FROM access").fetchone()
                self.path(self.logical_root / ".placement-check")
            except BaseException:
                connection.close()
                raise
        _access.roots = active | {key}
        try:
            yield
        finally:
            _access.roots = active
            connection.rollback()
            connection.close()

    def _placement(self):
        settings = read(self.state / "storage-settings.json", {})
        placement = settings.get("roles", {}).get(ROLE, {})
        physical = Path(placement.get("active_path") or self.logical_root).absolute()
        if physical == self.logical_root:
            if self.logical_root.resolve() != self.logical_root:
                raise ValueError("Application recovery root uses an unregistered link")
            return self.logical_root, placement
        physical, placement, marker, job = self._observe_external_placement(settings)
        from .recovery_path_binding import destination_matches
        if not destination_matches(self.state, settings, placement, physical, marker, job):
            raise ValueError("Application recovery placement is unavailable or its committed identity changed")
        return physical, placement

    def _observe_external_placement(self, settings):
        """Read the owned relocation without admitting its changed destination."""
        placement = settings.get("roles", {}).get(ROLE, {})
        physical = Path(placement.get("active_path") or self.logical_root).absolute()
        marker = read(physical / ".adaos-migration-owner.json", {})
        job_id = marker.get("job_id", "")
        if len(job_id) != 64 or any(c not in "0123456789abcdef" for c in job_id):
            raise ValueError("Application recovery placement has no exact migration ownership")
        job = read(self.state / "migrations" / job_id / "job.json", {})
        if (physical.resolve() != physical or not physical.is_dir()
                or placement.get("compatibility_path") != str(self.logical_root)
                or self.logical_root.resolve() != physical
                or job.get("role") != ROLE or job.get("status") != "completed"
                or job.get("node_id") != settings.get("node_id")
                or job.get("source") != str(self.logical_root)
                or marker.get("admission_root") != str(self.logical_root)
                or (job.get("recovery_verification") or {}).get("adapter_version") != ADAPTER_VERSION
                or not job.get("content_digest")
                or job.get("copied_bytes") != job.get("bytes") or job.get("verified_bytes") != job.get("bytes")
                or job.get("volume_id") != placement.get("active_volume_id")
                or volume(physical)["id"] != job.get("volume_id")):
            raise ValueError("Application recovery placement is unavailable or its committed identity changed")
        return physical, placement, marker, job

    def path(self, path: Path) -> Path:
        """Return the stable logical path after checking its physical owner.

        Ordinary runtime data keeps the existing private-root/no-links policy.
        Only the exact committed compatibility root is an admitted alias.
        """
        absolute = Path(path).absolute()
        if ".." in absolute.parts:
            raise ValueError("Application data path contains parent traversal")
        if absolute.is_relative_to(self.private) and not absolute.is_relative_to(self.logical_root):
            if absolute == self.private or absolute.resolve() != absolute:
                raise ValueError("Application data path escaped its private owner root or used a link")
            # Retained originals are recovery evidence, never the active writer.
            placement = read(self.state / "storage-settings.json", {}).get("roles", {}).get(ROLE, {})
            retained = placement.get("retained_source")
            if retained and absolute.is_relative_to(Path(retained)):
                raise ValueError("Retained recovery originals are read-only migration evidence")
            return absolute
        physical, _placement = self._placement()
        if absolute.is_relative_to(self.logical_root):
            relative = absolute.relative_to(self.logical_root)
        elif physical != self.logical_root and absolute.is_relative_to(physical):
            relative = absolute.relative_to(physical)
        else:
            raise ValueError("Application data path escaped its private owner root")
        if not relative.parts or absolute.resolve() != physical / relative:
            raise ValueError("Application recovery path used a nested link or escaped its owner")
        if relative.parts[0] == ".rotation-quarantine":
            raise ValueError("The recovery quarantine is owned by Application rotation")
        if self.rotation_stage(relative.parts[0]) in {"purging", "purged"}:
            raise ValueError("Application recovery point payload has been retired")
        return self.logical_root / relative


def recovery_access(method):
    @wraps(method)
    def admitted(self, *args, **kwargs):
        root = self.private if hasattr(self, "private") else self.root
        storage = ApplicationRecoveryStorage(root)
        with storage.access():
            area = getattr(self, "recovery", None)
            if area is not None and area.parent == storage.logical_root:
                if storage.rotation_stage(area.name) == "purging":
                    raise ValueError("Application recovery point is being purged")
            return method(self, *args, **kwargs)
    admitted._adaos_recovery_adapter_version = ADAPTER_VERSION
    return admitted


def recovery_adapters_ready():
    """Qualify the actual loaded writers, including a development process
    which first imports this migrator after its source files were updated.
    Never reload modules or admit a mixed old/new writer generation.
    """
    from .data_lifecycle import LocalApplicationDataLifecycle, _SkillMemoryTransition, _StateFileTransition
    from .blob_data_transition import BlobDataTransition
    from .sqlite_data_transition import SQLiteDataTransition
    from .lifecycle_operations import ApplicationLifecycleOperations

    methods = [getattr(LocalApplicationDataLifecycle, name, None) for name in (
        'prepare_beta', 'accept_beta', 'reject_beta', 'select_stable_attempt',
        'verify_or_restore_missing_stable_data', 'abort_beta_preparation', 'abort_stable_adoption_before_effects')]
    for adapter in (SQLiteDataTransition, BlobDataTransition, _SkillMemoryTransition, _StateFileTransition):
        methods.extend((getattr(adapter, 'snapshot', None), getattr(adapter, 'install', None)))
    methods.extend((getattr(SQLiteDataTransition, 'migrate', None), getattr(BlobDataTransition, 'inventory', None)))
    return (getattr(ApplicationLifecycleOperations, 'RECOVERY_ADMISSION_VERSION', None) == ADAPTER_VERSION
            and all(getattr(method, '_adaos_recovery_adapter_version', None) == ADAPTER_VERSION for method in methods))


def verify_relocated_points(job, ledger, deadline):
    """Bounded restore-path/identity verification after the byte verification.

    Legacy evidence remains unclassified and retained; copying it never asserts
    that every historical archive has a usable business-data restore adapter.
    """
    checked = 0
    while time.monotonic() < deadline and checked < 200:
        row = ledger.execute("SELECT rowid,path,kind FROM entries WHERE rowid>? ORDER BY rowid LIMIT 1",
                             (job.get("recovery_cursor", 0),)).fetchone()
        if row is None:
            job["recovery_verification"] = {"adapter_version": ADAPTER_VERSION,
                "registered_points": job.get("registered_recovery_points", 0),
                "unclassified_points_retained": job.get("unclassified_recovery_points", 0),
                "scope": "native_lifecycle_path_identity; content_verified_by_chunk_ledger"}
            job["phase"] = "seal"
            return
        cursor, relative, kind = row
        if kind == "dir" and '/' not in relative:
            point = Path(job["destination"]) / relative
            marker = point / ".adaos-recovery.json"
            if not marker.exists():
                job["unclassified_recovery_points"] = job.get("unclassified_recovery_points", 0) + 1
            else:
                from adaos.services.node_maintenance.migration import _plain
                if _plain(marker).st_size > 65536:
                    raise ValueError("Recovery point metadata exceeds its bounded native contract")
                metadata = read(marker, {})
                if metadata.get("schema") != "adaos.recovery.point.v1" or metadata.get("adapter") != "applications.lifecycle":
                    raise ValueError("Recovery point has an unsupported native identity")
                identity = [metadata.get(k) for k in ("application_id", "candidate_id", "release_digest")]
                if not all(isinstance(value, str) and value for value in identity) or hashlib.sha256(json.dumps(identity).encode()).hexdigest() != relative:
                    raise ValueError("Recovery point identity does not match its immutable directory")
                job["registered_recovery_points"] = job.get("registered_recovery_points", 0) + 1
        job["recovery_cursor"] = cursor
        checked += 1
