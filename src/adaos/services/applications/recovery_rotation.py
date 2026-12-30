"""Owner-verified rotation of Application lifecycle recovery points."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat
import time

import psutil

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
from adaos.services.node_maintenance.storage import digest, read
from adaos.services.storage_hygiene import _DeleteBudget, _delete_tree_slice

from .recovery_budget import MIN_FREE_BYTES, plain, tree_entries
from .recovery_history import (
    HISTORY_VERSION, MAX_HISTORY_BYTES, POINT_ID, archived_files, capture, history_file,
    remove_archived_directory,
)
from .recovery_storage import ApplicationRecoveryStorage
from .runtime_channel import ApplicationRuntimeChannel
from .runtime_transition import _json
from .store import ApplicationStore
from .trial_retention import SupersededTrialRetention

QUARANTINE = ".rotation-quarantine"
STABLE_ROLLBACK_DAYS = 30
QUARANTINE_HOURS = 72
_MOVING = {"quarantining", "quarantined", "purging"}
_ARCHIVE_REASONS = {"history_only", "payload_retired"}


class RotationInterrupted(Exception):
    """The active Core yielded ownership before the next rotation effect."""


def _ensure_owner(continue_work):
    if continue_work is not None and not continue_work():
        raise RotationInterrupted()


def _time(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("An explicit time zone is required")
    return result


def _identity(path):
    info = plain(path)
    if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
        raise ValueError("Recovery rotation requires its exact physical directory")
    return [info.st_dev, info.st_ino]


def _tree_cut(path):
    total, signature, _, _ = _inventory_cut(path)
    return total, signature


def _inventory_cut(path):
    entries = []
    total = payload_bytes = payload_files = 0
    for item, info in tree_entries(path):
        relative = item.relative_to(path)
        entries.append((relative.as_posix(), info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns))
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
            if not history_file(relative, info.st_size):
                payload_bytes += info.st_size
                payload_files += 1
    return total, digest(sorted(entries)), payload_bytes, payload_files


def _marker(path):
    try:
        info = plain(path)
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        raise ValueError("Invalid bounded recovery point metadata")
    return read(path, {})


def _point_key(application, candidate, release):
    return hashlib.sha256(json.dumps([application, candidate, release]).encode()).hexdigest()


def _terminal(record):
    intent, receipts = record["intent"], record.get("receipts", {})
    if record.get("fingerprint") != hashlib.sha256(_json(intent).encode()).hexdigest():
        return False
    if record.get("aborted") is True:
        recovery = record.get("recovery", {})
        steps = (recovery.get("intent") or {}).get("steps") or []
        return bool(recovery.get("completed_at") and steps and not recovery.get("running_step") and
                    all(recovery.get("receipts", {}).get(step, {}).get("ok") is True for step in steps))
    return (record.get("completed") is True and not record.get("running_step") and not record.get("recovery")
            and bool(intent.get("steps")) and set(intent["steps"]) == set(receipts)
            and all(receipt.get("ok") is True for receipt in receipts.values()))


def _journals(state, application):
    path = ApplicationRuntimeChannel(state, application).path
    if not path.is_file():
        return ()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.25)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='transitions'").fetchone():
            return ()
        return tuple(json.loads(raw) for (raw,) in connection.execute("SELECT document FROM transitions"))


def _journal_identity(application, record):
    operation = record.get("operation_id", "").split(":")
    if len(operation) < 3 or operation[0] not in {"application-beta", "application-stable"} or operation[1] != application:
        return None
    mode, candidate = operation[0].removeprefix("application-"), operation[2]
    target = (record.get("intent") or {}).get("target") or {}
    root = "workspace" if mode == "stable" else f"trial:{candidate}"
    release = target.get("release_digest", "")
    if (target.get("application_id") != application or target.get("runtime_root_ref") != root
            or not re.fullmatch(r"[\w-]{1,180}", candidate) or not re.fullmatch(r"sha256:[a-f0-9]{64}", release)):
        return None
    return mode, candidate, release


def _stable_verified(record):
    receipts = record.get("receipts", {})
    return (record.get("completed") is True and _terminal(record)
            and receipts.get("protect_and_adopt_data", {}).get("ok") is True
            and receipts.get("publish_verify", {}).get("ok") is True)


def _stable_publication_time(record):
    if _stable_verified(record):
        try:
            return _time(record["progress"]["updated_at"])
        except (KeyError, TypeError, ValueError):
            pass
    return None


def _source_dependency_candidates(references, roots):
    """Follow Beta source edges backwards from runtime and owner holds."""
    sources = defaultdict(set)
    for candidate, reasons in references.items():
        for reason in reasons:
            kind, _, successor = reason.partition(":")
            if kind == "retained_data_source":
                sources[successor].add(candidate)
            else:
                roots.add(candidate)
    reachable = set(roots)
    pending = list(roots)
    while pending:
        for candidate in sources.get(pending.pop(), set()) - reachable:
            reachable.add(candidate)
            pending.append(candidate)
    return reachable


def _has_payload(path):
    return any(stat.S_ISREG(info.st_mode) and not history_file(item.relative_to(path), info.st_size)
               for item, info in tree_entries(path))


class RecoveryRotation:
    def __init__(self, base: Path, *, clock=None):
        self.storage = ApplicationRecoveryStorage(base)
        self.workspace = self.storage.private / "workspace"
        self.state = self.storage.private / "state"
        self.folder = self.storage.rotation
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _record(self, point):
        if not isinstance(point, str) or not POINT_ID.fullmatch(point):
            raise ValueError("An exact recovery point id is required")
        return self.folder / "points" / f"{point}.json"

    def status(self):
        pending = list(self._pending())
        return {"policy": {"beta_days": 0, "stable_days": STABLE_ROLLBACK_DAYS, "previous_stable_limit": 1,
                           "quarantine_hours": QUARANTINE_HOURS, "min_free_bytes": MIN_FREE_BYTES},
                "automatic": read(self.folder / "settings.json", {}).get("automatic", False),
                "last_review": read(self.folder / "review.json"),
                "last_apply": read(self.folder / "last-apply.json"),
                "quarantine": [{"point_id": item["point"]["point_id"], "bytes": item["point"]["bytes"],
                                "stage": item["stage"], "purge_after": item.get("owner_approved_purge_at") or item.get("purge_after"),
                                "owner_approved_purge": bool(item.get("owner_approved_purge_at"))} for item in pending]}

    def set_automatic(self, enabled):
        with self.storage.maintenance():
            atomic_write_json(self.folder / "settings.json", {"automatic": enabled})
        return {"automatic": enabled}

    def tick(self, *, continue_work=None):
        if not self.storage.logical_root.is_dir():
            return False
        progressed = self.advance(continue_work=continue_work)
        latest = read(self.folder / "review.json", {})
        transition = read(self.folder / "transition.json", {}).get("observed_at")
        if (not latest or self.clock() >= _time(latest["reviewed_at"]) + timedelta(days=1)
                or transition and _time(transition) > _time(latest["reviewed_at"])):
            latest = self.review(continue_work=continue_work)
            progressed = True
        if not read(self.folder / "settings.json", {}).get("automatic"):
            return progressed

        actor = "core:recovery-rotation"
        plan_digest = latest["plan_digest"]
        if not POINT_ID.fullmatch(plan_digest):
            raise ValueError("The exact reviewed recovery rotation plan is required")
        receipt = self.folder / "receipts" / f"{plan_digest}.json"
        if latest["candidates"] and read(receipt, {}).get("plan_digest") != plan_digest:
            self.apply(plan_digest, actor=actor, continue_work=continue_work)
            progressed = True

        # A reviewed plan can have more history points than one bounded batch.
        archive_checkpoint = self.folder / "automatic-history.json"
        if (latest.get("archive_candidates") and read(archive_checkpoint, {}).get("plan_digest") != plan_digest
                and self._history_ready()):
            batch = self.archive_history(plan_digest, actor=actor, continue_work=continue_work)
            if not batch["remaining"]:
                _ensure_owner(continue_work)
                atomic_write_json(archive_checkpoint, {"plan_digest": plan_digest})
            progressed = progressed or bool(batch["archived"])
        return progressed

    def hold(self, point, *, actor, reason, until=None):
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("A bounded reason is required for changing a recovery hold")
        now = self.clock()
        if until is not None and _time(until) <= now:
            raise ValueError("The recovery hold must end in the future")
        path = self._record(point)
        with self.storage.maintenance():
            root, _ = self.storage._placement()
            saved = read(path, {})
            if saved.get("stage") in {"purging", "purged"}:
                raise ValueError("Recovery data deletion has already started")
            if not (root / point).is_dir() and saved.get("stage") not in _MOVING:
                raise ValueError("Unknown recovery point")
            saved["hold"] = {"actor": actor, "reason": reason, "until": until, "changed_at": now.isoformat()}
            atomic_write_json(path, saved)
            if until is not None and saved.get("stage") in _MOVING:
                self._restore(root, point, saved, "explicit_hold")
        return {"point_id": point, "hold": saved["hold"]}

    def _observations(self, root, point_paths, now, *, purging=None):
        purging = purging or {}
        markers = {point: (purging[point]["owner_metadata"] if point in purging else
                           _marker(path / ".adaos-recovery.json")) for point, path in point_paths.items()}
        store = ApplicationStore(self.state)
        installations = {item.application_id: item for item in store.list_installations() if item.status == "active"}
        channels = {item.application_id: item for item in store.list_selected_runtime_editions()}
        live, held = SupersededTrialRetention(state_dir=self.state, workspace_root=self.workspace)._protected(as_of=now)
        applications = set(installations) | set(channels)
        applications.update(marker["application_id"] for marker in markers.values()
                            if isinstance(marker.get("application_id"), str) and marker["application_id"])
        matches = defaultdict(list)
        uncertain = set()
        for application in sorted(applications):
            for record in _journals(self.state, application):
                if not record.get("completed") and not record.get("aborted"):
                    uncertain.add(application)
                identity = _journal_identity(application, record)
                if identity is not None:
                    mode, candidate, release = identity
                    point = _point_key(application, candidate, release)
                    if point in point_paths:
                        matches[point].append((application, mode, candidate, release, record))

        stable_releases = {app: item.installed_release_digest for app, item in installations.items()}
        stable_releases.update({app: item.release_digest for app, item in channels.items() if item.runtime_root_ref == "workspace"})
        publications = defaultdict(list)
        for point, rows in matches.items():
            if point_paths[point].parent != root or read(self._record(point), {}).get("stage") in _MOVING | {"purged"}:
                continue
            for app, mode, _, release, record in rows:
                if mode != "stable" or markers[point].get("operation_id") != record.get("operation_id"):
                    continue
                published = _stable_publication_time(record)
                revision = ((record.get("completed_channel") or {}).get("edition_revision")
                            or record["intent"]["target"].get("revision", 0))
                if published is not None:
                    publications[app].append((published, revision if type(revision) is int else 0, release, point))
        verified_stable, rollback = set(), {}
        for app, release in stable_releases.items():
            current = max((item for item in publications[app] if item[2] == release), default=None)
            if current is None:
                continue
            verified_stable.add((app, release))
            until = current[0] + timedelta(days=STABLE_ROLLBACK_DAYS)
            if now < until:
                previous = sorted((item for item in publications[app] if item[2] != release and item[:2] < current[:2]),
                                  reverse=True)
                for item in previous:
                    if _has_payload(point_paths[item[3]]):
                        rollback[item[3]] = until
                        break
        from .lifecycle_operations import ApplicationLifecycleOperations
        activations = TrialActivationStore(self.state / "artifact_pipeline/trial-activations").list_all()
        candidate_ids = {item[2] for rows in matches.values() for item in rows}
        candidate_ids.update(ref["candidate_id"] for item in activations
                             if (ref := item.get("candidate_ref") or {}).get("candidate_id"))
        references = ApplicationLifecycleOperations.reference_index(self.state, self.workspace, store,
            candidate_ids, activations=activations, selected_editions=tuple(channels.values()), as_of=now)
        roots = {item.removeprefix("trial:") for item in live if item.startswith("trial:")}
        for point, rows in matches.items():
            hold = read(self._record(point), {}).get("hold") or {}
            held_by_owner = hold.get("until") and _time(hold["until"]) > now
            for app, _, candidate, release, _ in rows:
                if (release in held or release == stable_releases.get(app) or app in uncertain
                        or point in rollback or held_by_owner):
                    roots.add(candidate)
        protected_candidates = _source_dependency_candidates(references, roots)
        result = {}
        for point, path in point_paths.items():
            rows, marker = matches[point], markers[point]
            if marker:
                if marker.get("schema") != "adaos.recovery.point.v1" or marker.get("adapter") != "applications.lifecycle":
                    result[point] = {"reason": "unclassified"}
                    continue
                matching = [item for item in rows if item[4]["operation_id"] == marker.get("operation_id")]
                if (len(matching) != 1 or tuple(marker.get(key) for key in ("application_id", "candidate_id", "release_digest"))
                        != (matching[0][0], matching[0][2], matching[0][3])):
                    result[point] = {"reason": "owner_journal_unavailable"}
                    continue
            else:
                # Legacy points need both the exact hash identity and their
                # original intent. A directory name or file age proves neither.
                matching = []
                for item in rows:
                    native = item[4]["intent"]
                    retained = _marker(path / f"{item[1]}.intent.json")
                    confirmed = (native.get("contract_digest") and retained.get("contract") == native["contract_digest"]
                                 and retained.get("target") == native.get("target"))
                    if confirmed or (point in purging and item[4]["operation_id"] in purging[point]["matching_operations"]):
                        matching.append(item)
                if not matching:
                    result[point] = {"reason": "unclassified"}
                    continue
            application, _, candidate, release, _ = matching[0]
            stable = any(item[1] == "stable" and item[4].get("completed") for item in rows)
            row = {"application_id": application, "candidate_id": candidate, "release_digest": release,
                   "channel": "stable" if stable else "beta", "attribution": "registered" if marker else "legacy_intent",
                   "owner_metadata": marker, "matching_operations": [item[4]["operation_id"] for item in matching]}
            installed, selected = installations.get(application), channels.get(application)
            stable_release = stable_releases.get(application)
            activation = _marker(self.state / "artifact_pipeline/trial-activations" / f"{candidate}.json")
            if application in uncertain or not all(_terminal(item[4]) for item in rows):
                reason = "unfinished_operation"
            elif (activation.get("retention_holds") or activation.get("legal_hold") or
                  installed and (installed.rollback_holds or installed.uncertain_operation_refs)):
                reason = "owner_hold"
            elif any(path.joinpath(name).exists() for name in ("drive-public-downloads", "core-owned-state-retirement")) or any(
                    path.glob("stable-attempts/*/core-owned-state-retirement")):
                reason = "dependent_core_state"
            elif point in rollback:
                reason = "rollback_stable"
                row["rollback_until"] = rollback[point].isoformat()
            elif (candidate in protected_candidates or release in held or release == stable_release
                  or installed is not None and release == installed.installed_release_digest
                  or (selected is not None and release == selected.release_digest)):
                reason = "active_reference"
            elif stable and (application, stable_release) not in verified_stable:
                reason = "stable_replacement_unverified"
            else:
                reason = None
            basis = digest({"marker": marker, "journals": [item[4] for item in rows]})
            row.update(reason=reason, retirement_basis=basis, evidence=digest({"basis": basis,
                "selection": selected.to_dict() if selected else None, "installation": installed.to_dict() if installed else None,
                "activation": activation, "verified_stable": stable_release if (application, stable_release) in verified_stable else None}))
            result[point] = row
        return result

    def _review(self, root, now, *, only=None, continue_work=None):
        if not root.is_dir():
            return []
        paths = {path.name: path for path in sorted(root.iterdir()) if not path.name.startswith(".") and path.is_dir()}
        observations = self._observations(root, {name: path for name, path in paths.items() if POINT_ID.fullmatch(name)}, now)
        points = []
        for point, path in paths.items():
            _ensure_owner(continue_work)
            if only is not None and point not in only:
                continue
            saved = read(self._record(point), {}) if POINT_ID.fullmatch(point) else {}
            row = observations.get(point, {"reason": "unclassified"})
            hold = saved.get("hold") or {}
            if hold.get("until") and _time(hold["until"]) > now:
                row["reason"] = "explicit_hold"
            if saved.get("stage") in _MOVING | {"purged"}:
                row["reason"] = "payload_retired" if saved["stage"] == "purged" else "existing_rotation_record"
            total, signature, payload_bytes, payload_files = _inventory_cut(path)
            row.update(point_id=point, bytes=total, tree=signature, identity=_identity(path),
                       payload_bytes=payload_bytes, payload_files=payload_files, eligible_at=row.get("rollback_until"),
                       hold_revision=digest(hold))
            if not row["reason"]:
                row["reason"] = "eligible" if payload_files else "history_only"
            points.append(row)
        return points

    def review(self, *, continue_work=None):
        now = self.clock()
        with self.storage.access(), mutation_lock(self.folder / "review.lock", timeout_s=2):
            root, placement = self.storage._placement()
            points = self._review(root, now, continue_work=continue_work)
            candidates = sorted((point for point in points if point["reason"] == "eligible"),
                                key=lambda point: (-point["payload_bytes"], point["point_id"]))
            archive = [point["point_id"] for point in points if point["reason"] in _ARCHIVE_REASONS
                       and point["payload_files"] == 0 and point["bytes"] <= MAX_HISTORY_BYTES]
            directories = {point["point_id"] for point in points}
            archived = sum(path.stem not in directories for path in (self.folder / "history").glob("*.json")
                           if POINT_ID.fullmatch(path.stem))
            plan = {"schema": "adaos.application_recovery.rotation_plan.v1", "working_set_revision": 1,
                "reviewed_at": now.isoformat(),
                "root": str(root), "root_identity": _identity(root) if root.is_dir() else None,
                "quota_bytes": placement.get("quota_bytes"), "points": points, "candidates": candidates,
                "candidate_bytes": sum(point["payload_bytes"] for point in candidates),
                "payload_point_count": sum(point["payload_files"] > 0 for point in points),
                "history_point_count": sum(point["payload_files"] == 0 for point in points),
                "archive_candidates": archive, "archived_point_count": archived}
            plan["plan_digest"] = digest(plan)
            _ensure_owner(continue_work)
            atomic_write_json(self.folder / "review.json", plan)
            return plan

    def _checked_plan(self, plan_digest, root):
        plan = read(self.folder / "review.json", {})
        if (not isinstance(plan_digest, str) or not POINT_ID.fullmatch(plan_digest) or plan.get("plan_digest") != plan_digest or
                digest({key: value for key, value in plan.items() if key != "plan_digest"}) != plan_digest):
            raise ValueError("The exact reviewed recovery rotation plan is required")
        if plan.get("working_set_revision") != 1:
            raise ValueError("Review a new plan using the Application recovery working set")
        identity = _identity(root) if root.is_dir() else None
        if (str(root), identity) != (plan["root"], plan["root_identity"]):
            raise ValueError("Application recovery placement changed after rotation review")
        return plan

    def apply(self, plan_digest, *, actor, purge=False, continue_work=None):
        if not isinstance(plan_digest, str) or not POINT_ID.fullmatch(plan_digest):
            raise ValueError("The exact reviewed recovery rotation plan is required")
        if purge and actor.startswith("core:"):
            raise ValueError("Immediate purge requires an explicit owner approval")
        now = self.clock()
        with self.storage.maintenance(), mutation_lock(self.folder / "review.lock", timeout_s=2):
            receipt_path = self.folder / "receipts" / f"{plan_digest}.json"
            previous = read(receipt_path) or read(self.folder / "last-apply.json", {})
            if previous.get("plan_digest") == plan_digest:
                if purge and not previous.get("owner_approved_purge"):
                    raise ValueError("Review a fresh plan for immediate owner-approved purge")
                if not receipt_path.exists():
                    atomic_write_json(receipt_path, previous)
                return previous
            root, _ = self.storage._placement()
            plan = self._checked_plan(plan_digest, root)
            candidates = plan["candidates"]
            if candidates:
                self._check_writer_generation()
            selected = {row["point_id"] for row in candidates}
            current = {row["point_id"]: row for row in self._review(root, now,
                only=selected, continue_work=continue_work)} if selected else {}
            moved, changed = [], []
            for row in candidates:
                _ensure_owner(continue_work)
                point = row["point_id"]
                existing = read(self._record(point), {})
                if existing.get("plan_digest") == plan_digest and existing.get("stage") in _MOVING | {"purged"}:
                    if existing["stage"] == "quarantining":
                        self._restore(root, point, existing, "interrupted_quarantine")
                        changed.append(point)
                    else:
                        moved.append(point)
                    continue
                if row != current.get(point):
                    changed.append(point)
                    continue
                record = {**existing, "stage": "quarantining", "point": row, "root": str(root), "root_identity": plan["root_identity"],
                          "plan_digest": plan_digest, "actor": actor, "requested_at": now.isoformat()}
                if purge:
                    record["owner_approved_purge_at"] = now.isoformat()
                else:
                    record.pop("owner_approved_purge_at", None)
                atomic_write_json(self._record(point), record)
                self._finish_quarantine(root, record)
                moved.append(point)
            receipt = {"plan_digest": plan_digest, "actor": actor, "applied_at": now.isoformat(),
                       "owner_approved_purge": purge,
                       "quarantined": moved, "changed": changed,
                       "quarantined_bytes": sum(row["payload_bytes"] for row in candidates if row["point_id"] in moved)}
            atomic_write_json(receipt_path, receipt)
            atomic_write_json(self.folder / "last-apply.json", receipt)
            return receipt

    def archive_history(self, plan_digest, *, actor, limit=16, continue_work=None):
        """Remove checked history-only directories after committing their replay bytes."""
        if type(limit) is not int or not 1 <= limit <= 16:
            raise ValueError("An Application recovery history batch must contain 1 to 16 points")
        with self.storage.maintenance(), mutation_lock(self.folder / "review.lock", timeout_s=2):
            _ensure_owner(continue_work)
            if not self._history_ready():
                raise ValueError("The active Core must support archived Application recovery replay")
            root, _ = self.storage._placement()
            plan = self._checked_plan(plan_digest, root)
            if "archive_candidates" not in plan:
                raise ValueError("Review a new plan to archive Application recovery history")
            wanted = set(plan["archive_candidates"])
            rows = {point["point_id"]: point for point in plan["points"] if point["point_id"] in wanted}
            for point in wanted:
                self._record(point)
            present = {point for point in wanted if (root / point).is_dir()}
            current = self._review(root, self.clock(), only=present, continue_work=continue_work) if present else []
            ready, changed = [], []
            for row in current:
                point = row["point_id"]
                record = read(self._record(point), {})
                resumed = (record.get("history") or {}).get("plan_digest") == plan_digest
                if row["reason"] in _ARCHIVE_REASONS and not row["payload_files"] and (row == rows[point] or resumed):
                    ready.append((row, record))
                else:
                    changed.append(point)
            archived = []
            for row, record in ready[:limit]:
                _ensure_owner(continue_work)
                self._archive_point(root / row["point_id"], {"point": row, **record}, plan_digest, actor)
                archived.append(row["point_id"])
            self._remove_empty_quarantine(root)
            return {"plan_digest": plan_digest, "archived": archived, "changed": changed,
                    "remaining": len(ready) - len(archived)}

    def _archive_point(self, source, record, plan_digest, actor):
        record_path = self._record(source.name)
        identity = _identity(source)
        checkpoint = record.get("history")
        if checkpoint is None:
            archive, size = capture(source)
            path = self.folder / "history" / f"{source.name}.json"
            if path.resolve() != path:
                raise ValueError("Invalid Application recovery history location")
            atomic_write_json(path, archive)
            checkpoint = {"digest": digest(archive), "identity": identity, "bytes": size,
                          "archived_at": self.clock().isoformat(), "plan_digest": plan_digest, "actor": actor}
        if checkpoint["identity"] != identity:
            raise ValueError("Recovery history directory identity changed after archiving")
        files = archived_files(self.folder, source.name, checkpoint["digest"])
        if not record.get("history"):
            atomic_write_json(record_path, {**record, "stage": "purged", "history": checkpoint})
        remove_archived_directory(source, files)

    def _remove_empty_quarantine(self, root):
        folder = root / QUARANTINE
        if folder.is_dir() and _identity(folder)[0] == _identity(root)[0] and next(folder.iterdir(), None) is None:
            folder.rmdir()

    def _roots(self, root, record):
        if str(root) != record["root"] or _identity(root) != record["root_identity"]:
            raise ValueError("Recovery quarantine placement changed")
        point = record["point"]["point_id"]
        self._record(point)
        folder = root / QUARANTINE
        if folder.exists():
            if _identity(folder)[0] != record["root_identity"][0]:
                raise ValueError("Recovery quarantine must remain on the same volume")
        elif record["stage"] == "quarantining":
            folder.mkdir()
        return root / point, folder / point

    def _finish_quarantine(self, root, record):
        if record["stage"] != "quarantining":
            return
        source, target = self._roots(root, record)
        if source.exists() and not target.exists():
            if (_identity(source), _tree_cut(source)) != (record["point"]["identity"],
                    (record["point"]["bytes"], record["point"]["tree"])):
                raise ValueError("Recovery point changed before quarantine")
            source.rename(target)
        if source.exists() or _identity(target) != record["point"]["identity"]:
            raise ValueError("Recovery quarantine could not verify the rename")
        now = self.clock()
        atomic_write_json(self._record(source.name), {**record, "stage": "quarantined", "quarantined_at": now.isoformat(),
            "purge_after": (now + timedelta(hours=QUARANTINE_HOURS)).isoformat()})

    def _restore(self, root, point, record, reason):
        source, target = self._roots(root, record)
        if target.exists() and not source.exists():
            if _identity(target) != record["point"]["identity"]:
                raise ValueError("Quarantined recovery point changed before restoration")
            target.rename(source)
        if target.exists() or _identity(source) != record["point"]["identity"]:
            raise ValueError("Recovery restoration could not verify the rename")
        atomic_write_json(self._record(point), {**record, "stage": "restored", "restored_at": self.clock().isoformat(),
                                              "restore_reason": reason})

    def restore_for_use(self, point):
        """Called under the recovery admission mutex before a lifecycle path is used."""
        record = read(self._record(point), {})
        stage = record.get("stage")
        if stage in {"quarantining", "quarantined"}:
            root, _ = self.storage._placement()
            self._restore(root, point, record, "lifecycle_access")
        return stage

    def _pending(self):
        for path in (self.folder / "points").glob("*.json"):
            record = read(path, {})
            if record.get("stage") in _MOVING:
                yield record

    def has_quarantine(self):
        return next(self._pending(), None) is not None

    def _check_writer_generation(self):
        from adaos.services.node_maintenance.worker import observation
        worker = observation(self.storage.state)
        if worker["active"] and worker.get("application_recovery_rotation") != 1:
            raise ValueError("The active Core must support recovery quarantine before moving Application points")

    def _history_ready(self):
        from adaos.services.node_maintenance.worker import observation
        worker = observation(self.storage.state)
        if worker["active"]:
            return worker.get("application_recovery_history") == HISTORY_VERSION
        pid = worker.get("pid")
        return worker.get("status") == "stopped" or not (type(pid) is int and psutil.pid_exists(pid))

    def _retain_replay(self, source, target, record):
        """Leave small, exact operation evidence available at its original path."""
        if not record["replay"]:
            return record
        if "stub_identity" not in record:
            source.mkdir(exist_ok=True)
            if next(source.iterdir(), None) is not None:
                raise ValueError("An unexpected recovery source appeared before retaining replay evidence")
            record["stub_identity"] = _identity(source)
            atomic_write_json(self._record(source.name), record)
        if _identity(source) != record["stub_identity"]:
            raise ValueError("Recovery replay directory identity changed")
        for relative, expected in record["replay"].items():
            retained, original = target / relative, source / relative
            path = retained if retained.exists() else original
            info = plain(path)
            if (not stat.S_ISREG(info.st_mode) or [info.st_ino, info.st_size] != expected or path.resolve() != path):
                raise ValueError("Recovery replay evidence changed")
            if path == retained:
                if original.exists() or original.resolve() != original:
                    raise ValueError("Recovery replay evidence already occupies the original path")
                original.parent.mkdir(parents=True, exist_ok=True)
                retained.rename(original)
        return record

    def advance(self, *, continue_work=None, limit=1, plan_digest=None):
        """Revalidate approved quarantine before reclaiming bounded slices."""
        if type(limit) is not int or not 1 <= limit <= 16:
            raise ValueError("An Application recovery purge batch must contain 1 to 16 points")
        now = self.clock()
        scheduled = list(self._pending())
        due = [record for record in scheduled if (plan_digest is None or record.get("plan_digest") == plan_digest)
               and (record["stage"] == "quarantining" or _time(record.get("owner_approved_purge_at") or record["purge_after"]) <= now)]
        if not due:
            return False
        due.sort(key=lambda item: (item.get("owner_approved_purge_at") or item.get("purge_after", ""), -item["point"]["bytes"]))
        with self.storage.maintenance():
            _ensure_owner(continue_work)
            self._check_writer_generation()
            root, _ = self.storage._placement()
            paths = {path.name: path for path in root.iterdir() if POINT_ID.fullmatch(path.name)}
            purging = {}
            for record in self._pending():
                point = record["point"]["point_id"]
                _, target = self._roots(root, record)
                if target.is_dir():
                    paths[point] = target
                    if record["stage"] == "purging":
                        purging[point] = record["point"]
            observations = self._observations(root, paths, now, purging=purging)
            progressed = False
            for item in due[:limit]:
                _ensure_owner(continue_work)
                point = item["point"]["point_id"]
                record = read(self._record(point), {})
                if record.get("stage") in _MOVING:
                    progressed = self._advance_point(root, point, record, observations, now, continue_work) or progressed
            if progressed:
                self._remove_empty_quarantine(root)
            return progressed

    def _advance_point(self, root, point, record, observations, now, continue_work):
        if record["stage"] == "quarantining":
            self._restore(root, point, record, "interrupted_quarantine")
            return True
        source, target = self._roots(root, record)
        if source.exists() and record["stage"] != "purging":
            if record["stage"] != "quarantined" or target.exists():
                raise ValueError("Recovery source reappeared during rotation")
            self._restore(root, point, record, "interrupted_restore")
            return True
        if record["stage"] != "purging" or target.exists():
            current = observations[point]
            hold = record.get("hold") or {}
            protected = (current["reason"] or current.get("retirement_basis") != record["point"]["retirement_basis"]
                         or (hold.get("until") and _time(hold["until"]) > now))
            if protected:
                if record["stage"] == "purging":
                    raise ValueError("A reference changed after recovery purge started")
                self._restore(root, point, record, "retention_evidence_changed")
                return True
            if _identity(target) != record["point"]["identity"]:
                raise ValueError("Quarantine identity changed before purge")
            if record["stage"] != "purging" and _tree_cut(target) != (record["point"]["bytes"], record["point"]["tree"]):
                self._restore(root, point, record, "payload_changed")
                return True
        _ensure_owner(continue_work)
        if record["stage"] != "purging":
            replay = {path.relative_to(target).as_posix(): [info.st_ino, info.st_size]
                      for path, info in tree_entries(target)
                      if stat.S_ISREG(info.st_mode) and history_file(path.relative_to(target), info.st_size)}
            record = {**record, "stage": "purging", "replay": replay}
            atomic_write_json(self._record(point), record)
        record = self._retain_replay(source, target, record)
        budget = _DeleteBudget(max_entries=400, deadline=time.monotonic() + .25)
        _delete_tree_slice(target, budget=budget)
        if not target.exists():
            replay_bytes = sum(item[1] for item in record["replay"].values())
            record = {**record, "stage": "purged", "purged_at": now.isoformat(),
                      "logical_bytes_removed": record["point"]["bytes"] - replay_bytes}
            atomic_write_json(self._record(point), record)
            if record["replay"] and replay_bytes <= MAX_HISTORY_BYTES and self._history_ready():
                _ensure_owner(continue_work)
                self._archive_point(source, record, record["plan_digest"], record["actor"])
        return budget.entries > 0 or not target.exists()
