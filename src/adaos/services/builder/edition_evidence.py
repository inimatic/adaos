"""Compare retained Application editions by logical release ancestry and named checks."""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from pathlib import PurePosixPath
import re

from adaos.services.applications.access_management import ApplicationAccessManagementService
from adaos.services.applications.service import ApplicationService
from adaos.services.applications.store import ApplicationStoreError
from adaos.services.artifact_pipeline.candidates import GENESIS_RELEASE_DIGEST, CandidateStore


def _retained_edition(store, app, digest):
    release = store.get_release(app.application_id, digest)
    source = release.project_release
    if (source.release_digest != digest or source.project_id != app.legacy_project_id
            or release.publisher_ref != app.publisher_ref):
        raise ValueError("Retained edition belongs to another Application or release")
    candidates = CandidateStore(store.state_dir / "artifact_pipeline" / "candidates")
    try:
        candidate = candidates.load(release.accepted_candidate_id) if release.accepted_candidate_id else None
    except FileNotFoundError:
        candidate = None
    if candidate and (candidate.project_id != source.project_id or candidate.release_digest != digest
                      or candidate.source_ref != source.source_ref or candidate.status != "accepted"):
        raise ValueError("Accepted Candidate and retained release disagree. Refresh the edition evidence")
    return release, candidate


def published_parent(store, app, digest):
    """Return only the parent verified by the published Candidate and its original source."""
    try:
        _, candidate = _retained_edition(store, app, digest)
        if not candidate or candidate.base_release_digest == GENESIS_RELEASE_DIGEST:
            return None
        parent, parent_candidate = _retained_edition(store, app, candidate.base_release_digest)
        if parent.project_release.source_ref == candidate.base_source_ref:
            return {"version": parent.project_release.version, "release_digest": parent.release_digest,
                    "separate_change": bool(parent_candidate and candidate.change_ids and parent_candidate.change_ids
                                            and set(candidate.change_ids).isdisjoint(parent_candidate.change_ids))}
    except (FileNotFoundError, ValueError, ApplicationStoreError):
        return None
    return None


def release_source_position(store, app, digest, candidate_id, changes):
    """A retained package can predate the introduction of approved release tracks."""
    try:
        release = store.get_release(app.application_id, digest)
        candidate = CandidateStore(store.state_dir / "artifact_pipeline" / "candidates").load(candidate_id)
    except (FileNotFoundError, ValueError, ApplicationStoreError):
        return {}
    source = release.project_release
    if (source.project_id != app.legacy_project_id or source.release_digest != digest or candidate.release_digest != digest or release.publisher_ref != app.publisher_ref
            or candidate.source_ref != source.source_ref or candidate.project_id != app.legacy_project_id):
        return {}
    result = {"source_commit": source.source_ref.revision, "change_ids": list(candidate.change_ids),
              "base_release_digest": candidate.base_release_digest}
    matches = set()
    for change in candidate.change_ids:
        for track, basis in changes.get(change, ()):
            if track == "development" or (track == "maintenance" and candidate.base_source_ref and candidate.base_release_digest == basis.get("release_digest")
                    and candidate.base_source_ref.to_dict() == basis.get("source")):
                matches.add(track)
    if len(matches) == 1:
        result["track"] = matches.pop()
    return result


def read_edition_source(store, app, digest, component_ref, entry_name, start_line, line_count, *, sync):
    """Return one bounded excerpt backed by the exact published source receipt."""
    from adaos.services.applications.test_acceptance import confirmed_source_change

    if not isinstance(component_ref, str) or not re.fullmatch(r"(project|skill|scenario):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", component_ref):
        raise ValueError("Select an owned Project, skill or scenario component")
    if not isinstance(entry_name, str) or not entry_name or len(entry_name) > 400:
        raise ValueError("Select an entry from the retained component inventory")
    name = PurePosixPath(entry_name)
    if (not name.parts or name.is_absolute() or name.as_posix() != entry_name
            or any(part.startswith(".") or ":" in part or "\\" in part or any(ord(char) < 32 for char in part) for part in name.parts)
            or type(start_line) is not int or start_line < 1 or type(line_count) is not int or not 1 <= line_count <= 40):
        raise ValueError("Select one component inventory entry, its first line, and up to 40 lines")
    kind, component_id = component_ref.split(":", 1)
    inventory_key = f"{kind}s/{component_id}/{entry_name}"
    record, candidate = _retained_edition(store, app, digest)
    source = record.project_release
    receipts = [v["source_custody"] for v in source.validation_evidence if isinstance(v.get("source_custody"), dict)]
    if not candidate or not receipts or any(receipt != receipts[0] for receipt in receipts):
        raise ValueError("Restore the accepted Candidate and its confirmed whole-Project source receipt")
    custody = receipts[0]
    change = confirmed_source_change(sync, candidate, source, custody)
    confirmed, snapshot = sync.read_confirmed_snapshot(source.project_id, change, operation_id=custody["operation_id"])
    if any(confirmed.get(k) != custody.get(k) for k in ("commit", "repository", "tree", "snapshot_digest", "retention_ref", "operation_id")):
        raise ValueError("The live source proof differs from the accepted edition")
    data = next((raw for entry, raw in snapshot.entries if entry == inventory_key), None)
    if data is None:
        raise ValueError("This path is absent from the retained Project source inventory")
    if b"\x00" in data:
        raise ValueError("Select a UTF-8 text source file")
    try:
        lines = data.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError as exc:
        raise ValueError("Select a UTF-8 text source file") from exc
    if start_line > len(lines):
        raise ValueError(f"This source file contains {len(lines)} lines")
    excerpt = lines[start_line - 1:start_line - 1 + line_count]
    body = "\n".join(excerpt)
    if len(body.encode("utf-8")) > 8192:
        raise ValueError("Select a shorter range within the 8192-byte excerpt limit")
    return {"schema": "adaos.builder.edition_source_excerpt.v1", "application_id": app.application_id,
            "release_digest": digest, "source_ref": source.source_ref.to_dict(), "snapshot_digest": snapshot.digest,
            "component_ref": component_ref, "entry_name": entry_name,
            "file_digest": "sha256:" + sha256(data).hexdigest(), "start_line": start_line,
            "end_line": start_line + len(excerpt) - 1, "total_lines": len(lines), "text": body}


def compare_editions(store, app, left_digest, right_digest, check_ids):
    if (not isinstance(check_ids, (list, tuple)) or not 1 <= len(check_ids) <= 24
            or any(not isinstance(key, str) or not key.strip() or len(key) > 128 for key in check_ids)
            or len(set(check_ids)) != len(check_ids)):
        raise ValueError("Select one to 24 distinct acceptance check IDs to compare")
    editions = {}

    def edition(digest):
        if digest not in editions:
            editions[digest] = _retained_edition(store, app, digest)
        return editions[digest]

    def lineage(head):
        path = []
        current = head
        expected_source = None
        while len(path) < 32:
            try:
                release, candidate = edition(current)
            except FileNotFoundError:
                if not path:
                    raise
                return path, "parent_release_unavailable"
            if expected_source is not None and release.project_release.source_ref != expected_source:
                raise ValueError("The parent release source differs from the original Candidate basis")
            if current in path:
                raise ValueError("Retained Candidate ancestry contains a cycle")
            path.append(current)
            if not candidate:
                return path, "candidate_unavailable"
            if candidate.base_release_digest == GENESIS_RELEASE_DIGEST:
                return path, "complete"
            current, expected_source = candidate.base_release_digest, candidate.base_source_ref
        return path, "ancestry_limit"

    left, left_status = lineage(left_digest)
    right, right_status = lineage(right_digest)
    ancestor = next((digest for digest in left if digest in right), None)
    reports = ApplicationAccessManagementService(ApplicationService(store)).list_verification_reports(app.application_id)

    def view(digest):
        release, candidate = editions[digest]
        source = release.project_release
        matching = [row for row in reports if row["release_digest"] == digest
                    and row["source_commit"] == source.source_ref.revision and row["release_scope"] == "publication"
                    and row["permission_profile_digest"] == release.permission_profile.digest]
        observations = {key: [] for key in check_ids}
        matching.sort(key=lambda row: (datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")), row["report_digest"]),
                      reverse=True)
        for report in matching:
            at = datetime.fromisoformat(report["created_at"].replace("Z", "+00:00"))
            for check in report["checks"]:
                latest = observations.get(check["id"])
                if latest is not None and (not latest or latest[0][0] == at):
                    latest.append((at, report["report_digest"], check))

        checks = {}
        for key, latest in observations.items():
            if not latest:
                checks[key] = {"id": key, "result": "not_observed"}
                continue
            observed_at, report_digest, check = latest[0]
            different = next((row for row in latest if row[2]["result"] != check["result"]), None)
            if different:
                checks[key] = {"id": key, "result": "inconclusive", "reason": "conflicting_reports",
                               "observed_at": observed_at.isoformat(),
                               "observations": [{"result": record["result"], "report_digest": witness}
                                                for _, witness, record in (latest[0], different)]}
            else:
                checks[key] = {**check, "report_digest": report_digest, "observed_at": observed_at.isoformat()}
        return {"release_digest": digest, "version": source.version, "source_ref": source.source_ref.to_dict(),
                "candidate_id": candidate.candidate_id if candidate else None,
                "parent_release_digest": candidate.base_release_digest if candidate and candidate.base_release_digest != GENESIS_RELEASE_DIGEST else None,
                "report_digest": matching[0]["report_digest"] if matching else None, "checks": checks}

    return {"schema": "adaos.builder.edition_comparison.v1", "application_id": app.application_id,
            "left": view(left_digest), "right": view(right_digest), "common_ancestor": view(ancestor) if ancestor else None,
            "ancestry": {"left": left_status, "right": right_status}}
