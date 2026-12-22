"""Installed reverse impact from the committed native Workspace resolution set."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Literal, Mapping, get_args

from adaos.domain.artifact_release import WorkspaceLock, canonical_payload_digest, sha256_digest
from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.artifact_pipeline.workspace_observation import (
    WorkspaceLockObservation, WorkspaceLockObservationError, observe_workspace_lock,
)
from adaos.services.capability_binding_state.local_state import BINDING_INSTANCE_DIRECTORY, STATE_SPACE_DIRECTORY
from adaos.services.mutation_lock import MutationLockTimeout
from .cbs_contract_addresses import CBS_CONTRACT_KINDS
from .registry_navigation import InstalledApplicationImpactPage, NavigationProjectionUnavailable


_APPLICATION_RESOLUTION = "application_resolution"
_MEMBER_RELATIONS = {
    "binding_instance": ("binding_instances", "revision_digest"),
    "state_space": ("state_attachments", "revision_digest"),
    "evidence_assessment": ("evidence", "assessment_digest"),
    _APPLICATION_RESOLUTION: ("resolutions", "resolution_digest"),
}
_PROVIDER_OBSERVATION = "provider_observation"
_BINDING_IDENTITY = "binding_identity"
_STATE_IDENTITY = "state_identity"
_EVIDENCE_CLAIM = "evidence_claim"
_LOCAL_IDENTITY_KINDS = {BINDING_INSTANCE_DIRECTORY: _BINDING_IDENTITY, STATE_SPACE_DIRECTORY: _STATE_IDENTITY}
CBS_ASSESSMENT_REF_PATTERN = "^evidence-assessment:"
_DEPENDENCY_PROFILE_VERSION = 7
CBSDependencyKind = Literal[
    "binding_instance", "state_space", "evidence_assessment", "capability_contract", "state_contract", "binding_definition",
    "provider_observation", "application_resolution",
]
CBS_IMPACT_KINDS = get_args(CBSDependencyKind)
_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _file_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        value = path.stat()
    except FileNotFoundError:
        return None
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


@dataclass(slots=True)
class WorkspaceCBSDependencyWatch:
    _settled_source: tuple[Path, Path, tuple[int, ...] | None, tuple[int, ...] | None] | None = None

    def observe(
        self, state_dir: Path, workspace_dir: Path, *, cancelled: Callable[[], bool] = lambda: False,
    ) -> dict[str, Any]:
        from adaos.services.application_registry_projection import ApplicationRegistryProjection

        if cancelled():
            return {"status": "deferred"}
        lock_path = workspace_dir / ".adaos" / "workspace.lock.json"
        lock_stamp = _file_stamp(lock_path)
        database_stamp = _file_stamp(ApplicationRegistryProjection(state_dir).db_path)
        source = (state_dir, lock_path, lock_stamp, database_stamp[:2] if database_stamp is not None else None)
        if source == self._settled_source:
            return {"status": "unchanged"}
        result = rebuild_current_cbs_dependencies(state_dir, workspace_dir, only_if_unprepared=True)
        # File metadata schedules reconciliation. The indexed read and the
        # owner publishing recovery still verify the exact native bytes.
        if result["status"] in {"ready", "not_required"} and _file_stamp(lock_path) == lock_stamp:
            self._settled_source = source
        return result


def _read_committed_admission(state_dir: Path, member: Mapping[str, Any]) -> dict[str, Any]:
    from .cbs_admission import NativeApplicationCBSAdmissionService

    try:
        exact = NativeApplicationCBSAdmissionService(state_dir).get_exact(member["application_ref"], member["admission_digest"])
    except FileNotFoundError as exc:
        raise NavigationProjectionUnavailable("cbs_committed_admission_unavailable") from exc
    if (exact["project_release_digest"] != member["project_release_digest"]
            or {(row["resolution_ref"], row["resolution_digest"]) for row in exact["resolutions"]}
            != {(row["resolution_ref"], row["resolution_digest"]) for row in member["resolutions"]}):
        raise NavigationProjectionUnavailable("cbs_committed_admission_mismatch")
    return exact


def _read_committed_contracts(
    state_dir: Path, member: Mapping[str, Any], admission: Mapping[str, Any] | None = None,
) -> dict[str, list[str]]:
    from .cbs_activation import resolution_contract_dependencies

    if "contract_dependencies" in member:
        value = member["contract_dependencies"]
        if (not isinstance(value, dict) or set(value) != set(CBS_CONTRACT_KINDS)
                or any(not isinstance(revisions, list)
                       or any(not isinstance(revision, str) or not _DIGEST.fullmatch(revision) for revision in revisions)
                       for revisions in value.values())):
            raise NavigationProjectionUnavailable("cbs_resolution_contracts_invalid")
        return value
    # Older Workspace sets provide the exact admission and its child identities.
    exact = admission if admission is not None else _read_committed_admission(state_dir, member)
    return resolution_contract_dependencies(exact["resolutions"])


def _read_committed_assessment_refs(
    state_dir: Path, member: Mapping[str, Any], admission: Mapping[str, Any] | None,
) -> dict[str, str]:
    if "assessment_refs" in member:
        references = member["assessment_refs"]
        digests = {item["assessment_digest"] for item in member["evidence"]}
        if (not isinstance(references, dict) or not references.keys() <= digests
                or any(not isinstance(ref, str) or not re.match(CBS_ASSESSMENT_REF_PATTERN, ref) for ref in references.values())):
            raise NavigationProjectionUnavailable("cbs_resolution_assessment_refs_invalid")
        return references
    if not member["evidence"]:
        return {}
    from .cbs_activation import resolution_assessment_refs

    try:
        exact = admission if admission is not None else _read_committed_admission(state_dir, member)
        return resolution_assessment_refs(exact, member["evidence"])
    except (NavigationProjectionUnavailable, OSError, ValueError, KeyError, TypeError):
        # A retained member can still supply its committed digest edge. The
        # stable-reference read needs the exact historical admission.
        return {}


def _member_address(member: Mapping[str, Any]) -> tuple[str, str, str] | None:
    ref = member.get("application_ref")
    if not isinstance(ref, str) or not ref.startswith("application:"):
        return None
    application_id = ref.removeprefix("application:")
    release_digest, admission_digest = member["project_release_digest"], member["admission_digest"]
    if (not _ID.fullmatch(application_id) or not isinstance(release_digest, str) or not _DIGEST.fullmatch(release_digest)
            or not isinstance(admission_digest, str) or not _DIGEST.fullmatch(admission_digest)):
        raise NavigationProjectionUnavailable("cbs_resolution_member_invalid")
    return application_id, release_digest, admission_digest


def _member_revisions(
    state_dir: Path, member: Mapping[str, Any], admission: Mapping[str, Any] | None,
) -> dict[str, list[str]]:
    revisions = _read_committed_contracts(state_dir, member, admission)
    revisions = revisions | {kind: [item[address] for item in member[relation]]
                             for kind, (relation, address) in _MEMBER_RELATIONS.items()}
    # Local revisions and provider observations can advance independently of
    # the WorkspaceLock. Use the same stable identity as the native directory.
    revisions[_BINDING_IDENTITY] = [sha256_digest(item["ref"].encode("utf-8")) for item in member["binding_instances"]]
    revisions[_STATE_IDENTITY] = [sha256_digest(item["state_space_ref"].encode("utf-8")) for item in member["state_attachments"]]
    revisions[_EVIDENCE_CLAIM] = [item["claim_digest"] for item in member["evidence"] if "claim_digest" in item]
    return revisions


def _indexed_scope(workspace_dir: Path, *, canonical_project_slots: bool = True) -> str:
    address = {"workspace_dir": str(workspace_dir.resolve())}
    if canonical_project_slots:
        address["slot_address"] = "project_release"
    return canonical_payload_digest(address)


def _resolution_set(lock: WorkspaceLock | WorkspaceLockObservation | None) -> tuple[str, str] | None:
    if isinstance(lock, WorkspaceLockObservation):
        address = lock.cbs_resolution
        return address if address is not None and address[0].startswith("application-resolution:workspace-set/") else None
    if lock is None or lock.cbs is None:
        return None
    ref, digest = lock.cbs["application_resolution_ref"], lock.cbs["application_resolution_digest"]
    return (ref, digest) if ref.startswith("application-resolution:workspace-set/") else None


def _read_workspace_lock_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _decode_workspace_lock(source: bytes | None) -> WorkspaceLock | None:
    if source is None:
        return None
    try:
        value = json.loads(source)
        if not isinstance(value, Mapping):
            raise ValueError("WorkspaceLock must be an object")
        return WorkspaceLock.from_mapping(value)
    except (ValueError, KeyError, TypeError) as exc:
        raise NavigationProjectionUnavailable("cbs_workspace_lock_unavailable") from exc


def publish_committed_cbs_dependencies(
    state_dir: Path, workspace_dir: Path, *, previous_lock: WorkspaceLock | None, lock: WorkspaceLock,
    resolution_set: Mapping[str, Any], source_bytes_digest: str, changed_application_ref: str | None,
    changed_project_id: str | None = None, retired: bool = False,
) -> None:
    """Advance the read projection under the native Workspace writer lock."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    current = _resolution_set(lock)
    if current is None or current != (resolution_set["resolution_set_ref"], resolution_set["resolution_set_digest"]):
        raise NavigationProjectionUnavailable("cbs_workspace_resolution_cut_changed")
    lock_source = _read_workspace_lock_bytes(workspace_dir / ".adaos" / "workspace.lock.json")
    observed_lock = _decode_workspace_lock(lock_source)
    lock_digest = lock.to_dict()["lock_digest"]
    if lock_source is None or observed_lock is None or observed_lock.to_dict()["lock_digest"] != lock_digest:
        raise NavigationProjectionUnavailable("cbs_workspace_resolution_cut_changed")
    lock_bytes_digest = sha256_digest(lock_source)
    slots = {slot.slot_id: slot for slot in observed_lock.slots}
    project_slots = observed_lock.project_slots_by_release()
    scope = _indexed_scope(workspace_dir)
    legacy_scope = _indexed_scope(workspace_dir, canonical_project_slots=False)
    navigation = ApplicationRegistryProjection(state_dir).navigation
    with navigation._write() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS application_cbs_dependency_cut(
            scope TEXT PRIMARY KEY, resolution_ref TEXT NOT NULL, resolution_digest TEXT NOT NULL,
            source_bytes_digest TEXT NOT NULL, lock_digest TEXT NOT NULL, lock_bytes_digest TEXT NOT NULL,
            dependency_profile_version INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID""")
        columns = {row[1] for row in con.execute("PRAGMA table_info(application_cbs_dependency_cut)")}
        if "dependency_profile_version" not in columns:
            con.execute("""ALTER TABLE application_cbs_dependency_cut
                           ADD COLUMN dependency_profile_version INTEGER NOT NULL DEFAULT 0""")
        con.execute("""CREATE TABLE IF NOT EXISTS application_cbs_dependency_edge(
            scope TEXT NOT NULL, kind TEXT NOT NULL, dependency_digest TEXT NOT NULL,
            application_id TEXT NOT NULL, release_digest TEXT NOT NULL, admission_digest TEXT NOT NULL,
            slot_current INTEGER NOT NULL CHECK(slot_current IN (0,1)), assessment_ref TEXT,
            PRIMARY KEY(scope,kind,dependency_digest,application_id)) WITHOUT ROWID""")
        if "assessment_ref" not in {row[1] for row in con.execute("PRAGMA table_info(application_cbs_dependency_edge)")}:
            con.execute("ALTER TABLE application_cbs_dependency_edge ADD COLUMN assessment_ref TEXT")
        con.execute("""CREATE INDEX IF NOT EXISTS application_cbs_dependency_member
            ON application_cbs_dependency_edge(scope,application_id)""")
        con.execute("""CREATE INDEX IF NOT EXISTS application_cbs_assessment_address
            ON application_cbs_dependency_edge(scope,kind,assessment_ref,dependency_digest,application_id)
            WHERE assessment_ref IS NOT NULL""")
        con.execute("""CREATE TABLE IF NOT EXISTS application_cbs_resolution_member(
            scope TEXT NOT NULL, application_ref TEXT NOT NULL,
            payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL,
            PRIMARY KEY(scope,application_ref)) WITHOUT ROWID""")
        former = con.execute("""SELECT resolution_ref,resolution_digest,source_bytes_digest,lock_digest,lock_bytes_digest,
                                        dependency_profile_version
                                 FROM application_cbs_dependency_cut WHERE scope=?""", (scope,)).fetchone()
        prepared = former is not None and former["dependency_profile_version"] == _DEPENDENCY_PROFILE_VERSION
        members = resolution_set["members"]
        if changed_application_ref is not None and prepared and tuple(former)[:5] == (
                *current, source_bytes_digest, lock_digest, lock_bytes_digest):
            return
        previous_slots = {slot.slot_id: slot for slot in previous_lock.slots} if previous_lock is not None else {}
        if (changed_application_ref is not None and changed_project_id is not None
                and prepared and previous_lock is not None
                and {key: value for key, value in previous_slots.items() if key != changed_project_id}
                == {key: value for key, value in slots.items() if key != changed_project_id}
                and tuple(former)[:2] == _resolution_set(previous_lock)
                and former["lock_digest"] == previous_lock.to_dict()["lock_digest"]):
            members = [member for member in members if member.get("application_ref") == changed_application_ref]
            if len(members) != (0 if retired else 1):
                raise NavigationProjectionUnavailable("cbs_changed_resolution_member_invalid")
            changed_id = changed_application_ref.removeprefix("application:")
            con.execute("DELETE FROM application_cbs_dependency_edge WHERE scope=? AND application_id=?", (scope, changed_id))
            con.execute("DELETE FROM application_cbs_resolution_member WHERE scope=? AND application_ref=?",
                        (scope, changed_application_ref))
        else:
            con.execute("DELETE FROM application_cbs_dependency_edge WHERE scope=?", (scope,))
            con.execute("DELETE FROM application_cbs_resolution_member WHERE scope=?", (scope,))
        rows = []
        member_rows = []
        for member in members:
            address = _member_address(member)
            if address is not None:
                _, release_digest, _ = address
                slot_current = project_slots.get(release_digest) is not None
                if slot_current:
                    member_rows.append((scope, member["application_ref"], json.dumps(member),
                                        canonical_payload_digest(member)))
                admission = (_read_committed_admission(state_dir, member) if "contract_dependencies" not in member else None)
                refs = _read_committed_assessment_refs(state_dir, member, admission) if slot_current else {}
                for kind, revisions in _member_revisions(state_dir, member, admission).items():
                    rows.extend((scope, kind, digest, *address, slot_current,
                                 refs.get(digest) if kind == "evidence_assessment" else None)
                                for digest in sorted(set(revisions)))
        con.executemany("""INSERT INTO application_cbs_dependency_edge(
            scope,kind,dependency_digest,application_id,release_digest,admission_digest,slot_current,assessment_ref
            ) VALUES(?,?,?,?,?,?,?,?)""", rows)
        con.executemany("""INSERT INTO application_cbs_resolution_member(
            scope,application_ref,payload_json,payload_digest) VALUES(?,?,?,?)""", member_rows)
        con.execute("""INSERT INTO application_cbs_dependency_cut(
                           scope,resolution_ref,resolution_digest,source_bytes_digest,lock_digest,lock_bytes_digest,
                           dependency_profile_version
                       ) VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(scope) DO UPDATE SET resolution_ref=excluded.resolution_ref,
                       resolution_digest=excluded.resolution_digest,source_bytes_digest=excluded.source_bytes_digest,
                       lock_digest=excluded.lock_digest,lock_bytes_digest=excluded.lock_bytes_digest,
                       dependency_profile_version=excluded.dependency_profile_version""",
                    (scope, *current, source_bytes_digest, lock_digest, lock_bytes_digest, _DEPENDENCY_PROFILE_VERSION))
        con.execute("DELETE FROM application_cbs_dependency_edge WHERE scope=?", (legacy_scope,))
        con.execute("DELETE FROM application_cbs_dependency_cut WHERE scope=?", (legacy_scope,))
        con.execute("DELETE FROM application_cbs_resolution_member WHERE scope=?", (legacy_scope,))
    if changed_application_ref is not None:
        from adaos.services.application_launcher_events import publish_application_dashboard_changed

        application_id = changed_application_ref.removeprefix("application:")
        if _ID.fullmatch(application_id):
            publish_application_dashboard_changed(state_dir, application_id)


def rebuild_current_cbs_dependencies(
    state_dir: Path, workspace_dir: Path, *, only_if_unprepared: bool = False,
) -> dict[str, Any]:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from .cbs_activation import read_committed_cbs_resolution_set

    root = workspace_dir / ".adaos"
    lock_path = root / "workspace.lock.json"
    if not lock_path.exists():
        return {"status": "not_required"}
    try:
        with mutation_lock(root / ".workspace-writer.lock", timeout_s=0.25 if only_if_unprepared else 30.0):
            lock_source = _read_workspace_lock_bytes(lock_path)
            if lock_source is None:
                return {"status": "not_required"}
            if only_if_unprepared:
                navigation = ApplicationRegistryProjection(state_dir).navigation
                with navigation._read() as con:
                    prior = _current_dependency_cut(
                        con, _indexed_scope(workspace_dir), sha256_digest(lock_source), require_current_profile=True,
                    )
                if prior is not None:
                    return {"status": "ready", "resolution_set_digest": prior["resolution_digest"], "reused": True}
            lock = _decode_workspace_lock(lock_source)
            address = _resolution_set(lock)
            if lock is None or address is None:
                return {"status": "not_required"}
            record, source = read_committed_cbs_resolution_set(state_dir, *address)
            publish_committed_cbs_dependencies(
                state_dir, workspace_dir, previous_lock=None, lock=lock, resolution_set=record,
                source_bytes_digest=sha256_digest(source), changed_application_ref=None,
            )
    except MutationLockTimeout:
        if only_if_unprepared:
            return {"status": "deferred", "reason": "cbs_workspace_owner_busy"}
        raise
    return {"status": "ready", "resolution_set_digest": address[1], "members": len(record["members"])}


def _current_dependency_cut(
    con: sqlite3.Connection | None, scope: str, lock_source_digest: str, *, require_current_profile: bool,
) -> sqlite3.Row | None:
    if con is None or not con.execute("""SELECT 1 FROM sqlite_schema
                   WHERE type='table' AND name='application_cbs_dependency_cut'""").fetchone():
        return None
    profile = ""
    key = (scope, lock_source_digest)
    if require_current_profile:
        columns = {row[1] for row in con.execute("PRAGMA table_info(application_cbs_dependency_cut)")}
        if "dependency_profile_version" not in columns:
            return None
        profile = " AND dependency_profile_version=?"
        key += (_DEPENDENCY_PROFILE_VERSION,)
    return con.execute("""SELECT resolution_digest,source_bytes_digest,lock_digest
                          FROM application_cbs_dependency_cut WHERE scope=? AND lock_bytes_digest=?""" + profile,
                       key).fetchone()


def _resolution_bytes_match(state_dir: Path, cut: sqlite3.Row) -> bool:
    from .cbs_activation import _activation_root, _digest_token

    # Check the immutable owner bytes before serving a derived page, including
    # after an external edit to the committed resolution.
    source = _activation_root(state_dir) / "resolutions" / f"{_digest_token(cut['resolution_digest'])}.json"
    with source.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() == cut["source_bytes_digest"]


def observe_committed_cbs_member(
    state_dir: Path, workspace_dir: Path, lock: WorkspaceLock | WorkspaceLockObservation, application_ref: str,
) -> dict[str, Any] | None:
    """Hydrate one prepared member from the current verified Workspace cut."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    address = _resolution_set(lock)
    lock_path = workspace_dir / ".adaos" / "workspace.lock.json"
    if address is None:
        return None
    source_digest = lock.source_digest if isinstance(lock, WorkspaceLockObservation) else None
    scope = _indexed_scope(workspace_dir)
    navigation = ApplicationRegistryProjection(state_dir).navigation
    try:
        if source_digest is None:
            source = _read_workspace_lock_bytes(lock_path)
            if source is None:
                return None
            source_digest = sha256_digest(source)
        with navigation._read() as con:
            cut = _current_dependency_cut(con, scope, source_digest, require_current_profile=True)
            if cut is None or cut["resolution_digest"] != address[1]:
                return None
            if isinstance(lock, WorkspaceLockObservation) and cut["lock_digest"] != lock.lock_digest.strip().lower():
                return None
            row = con.execute("""SELECT payload_json,payload_digest FROM application_cbs_resolution_member
                WHERE scope=? AND application_ref=?""", (scope, application_ref)).fetchone()
        if row is None or not _resolution_bytes_match(state_dir, cut):
            return None
        source = _read_workspace_lock_bytes(lock_path)
        if source is None or sha256_digest(source) != source_digest:
            return None
        member = json.loads(row["payload_json"])
        if (not isinstance(member, dict) or member.get("application_ref") != application_ref
                or canonical_payload_digest(member) != row["payload_digest"]):
            return None
        return member
    except (OSError, sqlite3.Error, NavigationProjectionUnavailable, ValueError, TypeError):
        return None


def notify_local_cbs_identity_changes(
    state_dir: Path, workspace_dir: Path, addresses: set[tuple[str, str]], *, cancelled: Callable[[], bool],
    provider_addresses: set[str] | None = None,
    evidence_claim_addresses: set[str] | None = None,
) -> tuple[str, ...]:
    """Wake installed consumers of a changed native identity in the current Workspace cut."""
    from adaos.services.application_launcher_events import publish_application_dashboard_changed
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    requested = {(_LOCAL_IDENTITY_KINDS[directory], digest) for directory, digest in addresses}
    requested.update((_EVIDENCE_CLAIM, digest) for digest in evidence_claim_addresses or ())
    if provider_addresses:
        from adaos.services.capability_binding_state.evidence import ExternalChangeMonitorStore

        external = ExternalChangeMonitorStore.for_node(state_dir)
        for address in provider_addresses:
            if cancelled():
                return ()
            try:
                reference = external.observe_current_reference(address)
            except (OSError, ValueError):
                continue
            if reference is not None and reference.startswith("binding-instance:"):
                requested.add((_BINDING_IDENTITY, address))
    if not requested or cancelled():
        return ()
    lock_path = workspace_dir / ".adaos" / "workspace.lock.json"
    lock_source = _read_workspace_lock_bytes(lock_path)
    if lock_source is None:
        return ()
    scope = _indexed_scope(workspace_dir)
    navigation = ApplicationRegistryProjection(state_dir).navigation
    with navigation._read() as con:
        cut = _current_dependency_cut(con, scope, sha256_digest(lock_source), require_current_profile=True)
        if cut is None or navigation._current_state(con) is None:
            return ()
        rows = con.execute("""SELECT DISTINCT e.application_id FROM json_each(?) j
            CROSS JOIN application_cbs_dependency_edge e ON e.scope=?
                AND e.kind=json_extract(j.value,'$[0]') AND e.dependency_digest=json_extract(j.value,'$[1]')
                AND e.slot_current=1
            CROSS JOIN application_installation_index i ON i.application_id=e.application_id
                AND i.release_digest=e.release_digest AND i.status='active'
            ORDER BY e.application_id""", (json.dumps(sorted(requested)), scope)).fetchall()
    if not rows or cancelled() or not _resolution_bytes_match(state_dir, cut) or _read_workspace_lock_bytes(lock_path) != lock_source:
        return ()
    applications = tuple(row[0] for row in rows if _ID.fullmatch(row[0]))
    for application_id in applications:
        publish_application_dashboard_changed(state_dir, application_id)
    return applications


def _read_indexed_impact(state_dir: Path, workspace_dir: Path, lock_source: bytes | None,
                         kind: str, digest: str, *, offset: int, limit: int, assessment_ref: str | None = None,
                         require_prepared: bool = False,
                         ) -> tuple[str, InstalledApplicationImpactPage | None] | None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    if lock_source is None:
        return None
    scope = _indexed_scope(workspace_dir)
    navigation = ApplicationRegistryProjection(state_dir).navigation
    pending = False
    unresolved_address = False
    rows = ()
    with navigation._read() as con:
        cut = _current_dependency_cut(con, scope, sha256_digest(lock_source), require_current_profile=(
            require_prepared or kind in {_BINDING_IDENTITY, _APPLICATION_RESOLUTION} or assessment_ref is not None
        ))
        if con is None or cut is None:
            return None
        state = navigation._current_state(con)
        if state is not None:
            address = (scope, kind, digest)
            # Check pending installations anywhere in this dependency before
            # paging. The intent index supplies only current obligations.
            pending = con.execute("""SELECT 1 FROM application_navigation_intent n
                CROSS JOIN application_cbs_dependency_edge e ON e.application_id=n.application_id
                WHERE n.fact='installation' AND e.scope=? AND e.kind=? AND e.dependency_digest=?
                AND e.slot_current=1 LIMIT 1""", address).fetchone() is not None
            if not pending:
                query = """SELECT e.application_id,e.release_digest,e.admission_digest,i.revision
                    FROM application_cbs_dependency_edge e CROSS JOIN application_installation_index i
                    ON i.application_id=e.application_id AND i.release_digest=e.release_digest AND i.status='active'
                    WHERE e.scope=? AND e.kind=? AND e.dependency_digest=? AND e.slot_current=1"""
                filters = address
                if assessment_ref is not None:
                    unresolved_address = con.execute(query + " AND e.assessment_ref IS NULL LIMIT 1", address).fetchone() is not None
                    query += " AND e.assessment_ref=?"
                    filters += (assessment_ref,)
                if not unresolved_address:
                    rows = con.execute(query + " ORDER BY e.application_id LIMIT ? OFFSET ?",
                                       (*filters, limit, offset)).fetchall()
    if not _resolution_bytes_match(state_dir, cut):
        return None
    if pending:
        raise NavigationProjectionUnavailable("addressed_projection_pending")
    if unresolved_address:
        raise NavigationProjectionUnavailable("cbs_assessment_address_unavailable")
    if state is None:
        return cut["lock_digest"], None
    applications = []
    for row in rows:
        if (not _ID.fullmatch(row["application_id"]) or not _DIGEST.fullmatch(row["release_digest"])
                or not _DIGEST.fullmatch(row["admission_digest"])):
            raise NavigationProjectionUnavailable("cbs_resolution_member_invalid")
        applications.append({"application_id": row["application_id"], "release_digest": row["release_digest"],
                             "installation_revision": row["revision"], "admission_digest": row["admission_digest"]})
    return cut["lock_digest"], InstalledApplicationImpactPage(
        state["epoch_id"], int(state["generation"]), tuple(applications),
    )


def _read_legacy_members(state_dir: Path, workspace_dir: Path, lock_source: bytes | None,
                         kind: str, digest: str) -> tuple[str, list[tuple[str, str, str]]] | None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    if lock_source is None:
        return None
    navigation = ApplicationRegistryProjection(state_dir).navigation
    lock_bytes_digest = sha256_digest(lock_source)
    query = """SELECT c.resolution_digest,c.source_bytes_digest,c.lock_digest,
                      e.application_id,e.release_digest,e.admission_digest
               FROM application_cbs_dependency_cut c LEFT JOIN application_cbs_dependency_edge e
                 ON e.scope=c.scope AND e.kind=? AND e.dependency_digest=?
               WHERE c.scope=? AND c.lock_bytes_digest=?"""
    with navigation._read() as con:
        if con is None or not con.execute("""SELECT 1 FROM sqlite_schema
                       WHERE type='table' AND name='application_cbs_dependency_cut'""").fetchone():
            return None
        scope = _indexed_scope(workspace_dir, canonical_project_slots=False)
        rows = con.execute(query, (kind, digest, scope, lock_bytes_digest)).fetchall()
    if not rows or not _resolution_bytes_match(state_dir, rows[0]):
        return None
    lock_digest = rows[0]["lock_digest"]
    members = [(row["application_id"], row["release_digest"], row["admission_digest"])
               for row in rows if row["application_id"] is not None]
    if members:
        # A legacy cut still knows the exact dependency edges. Verify only
        # those members against the current lock until its owner republishes.
        lock = _decode_workspace_lock(lock_source)
        if lock is None or lock.to_dict()["lock_digest"] != lock_digest:
            return None
        slots = lock.project_slots_by_release({member[1] for member in members})
        members = [member for member in members if slots.get(member[1]) is not None]
    return lock_digest, members


def observe_installed_cbs_impact(
    state_dir: Path, workspace_dir: Path, kind: str, digest: str, *, offset: int, limit: int, assessment_ref: str | None = None,
    require_prepared: bool = False,
) -> tuple[str | None, InstalledApplicationImpactPage | None]:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    if assessment_ref is not None and (kind != "evidence_assessment" or not re.match(CBS_ASSESSMENT_REF_PATTERN, assessment_ref)):
        raise ValueError("An assessment reference requires an evidence assessment revision")
    if kind == _PROVIDER_OBSERVATION:
        from adaos.services.capability_binding_state.evidence import ExternalChangeMonitorStore

        try:
            observation = ExternalChangeMonitorStore.for_node(state_dir).get_exact(digest)
        except (OSError, TypeError, ValueError) as exc:
            raise NavigationProjectionUnavailable("cbs_provider_observation_unavailable") from exc
        kind = _BINDING_IDENTITY
        digest = sha256_digest(observation.dependency_ref.encode("utf-8"))
    path = workspace_dir / ".adaos" / "workspace.lock.json"
    lock_source = _read_workspace_lock_bytes(path)
    prepared = _read_indexed_impact(state_dir, workspace_dir, lock_source, kind, digest, offset=offset, limit=limit,
                                    assessment_ref=assessment_ref, require_prepared=require_prepared)
    if prepared is None:
        if kind == _BINDING_IDENTITY or assessment_ref is not None:
            return None, None
        if require_prepared or kind == _APPLICATION_RESOLUTION:
            try:
                lock = observe_workspace_lock(path)
            except WorkspaceLockObservationError:
                lock = _decode_workspace_lock(lock_source)
            if _read_workspace_lock_bytes(path) != lock_source:
                raise NavigationProjectionUnavailable("cbs_workspace_lock_changed_during_read")
            if _resolution_set(lock) is not None:
                return None, None
            if require_prepared:
                lock_digest = None
                if isinstance(lock, WorkspaceLockObservation):
                    lock_digest = lock.lock_digest
                elif lock is not None:
                    lock_digest = lock.to_dict()["lock_digest"]
                page = ApplicationRegistryProjection(state_dir).navigation.installed_cbs_dependency_impact(
                    {}, offset=offset, limit=limit,
                )
                prepared = lock_digest, page
        if prepared is None:
            prepared = _read_compatibility_impact(state_dir, workspace_dir, lock_source, kind, digest, offset=offset, limit=limit)
    if _read_workspace_lock_bytes(path) != lock_source:
        raise NavigationProjectionUnavailable("cbs_workspace_lock_changed_during_read")
    return prepared


def _read_compatibility_impact(state_dir: Path, workspace_dir: Path, lock_source: bytes | None,
                               kind: str, digest: str, *, offset: int, limit: int,
                               ) -> tuple[str | None, InstalledApplicationImpactPage | None]:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from .cbs_activation import NativeApplicationCBSActivationService

    prepared = _read_legacy_members(state_dir, workspace_dir, lock_source, kind, digest)
    if prepared is None:
        lock = _decode_workspace_lock(lock_source)
        slots = lock.project_slots_by_release() if lock is not None else {}
        lock_digest = lock.to_dict()["lock_digest"] if lock is not None else None
        members = []
        for member in NativeApplicationCBSActivationService._load_current_members(state_dir, lock):
            address = _member_address(member)
            if address is None:
                continue
            _, release_digest, _ = address
            if slots.get(release_digest) is None:
                continue
            if kind in CBS_CONTRACT_KINDS:
                revisions = _read_committed_contracts(state_dir, member)[kind]
            else:
                relation, address_field = _MEMBER_RELATIONS[kind]
                revisions = [item[address_field] for item in member[relation]]
            if digest in revisions:
                members.append(address)
    else:
        lock_digest, members = prepared
    matches: dict[str, tuple[str, str]] = {}
    for application_id, release_digest, admission_digest in members:
        if (not _ID.fullmatch(application_id) or not _DIGEST.fullmatch(release_digest)
                or not _DIGEST.fullmatch(admission_digest) or application_id in matches):
            raise NavigationProjectionUnavailable("cbs_resolution_member_invalid")
        matches[application_id] = release_digest, admission_digest

    page = ApplicationRegistryProjection(state_dir).navigation.installed_cbs_dependency_impact(
        matches, offset=offset, limit=limit,
    )
    return lock_digest, page
