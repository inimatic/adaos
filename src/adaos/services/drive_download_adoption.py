"""Adopt Drive download telemetry written into legacy skill data roots."""
from __future__ import annotations

import hashlib
import json
import re

from adaos.services.applications.recovery_storage import ApplicationRecoveryStorage
from adaos.services.applications.recovery_budget import reserve_recovery
from adaos.services.artifact_pipeline.storage import atomic_write_bytes, atomic_write_json, mutation_lock
from adaos.services import drive_public_links as drive


_EVENTS = drive._DOWNLOAD_EVENTS_FILENAME
_SUMMARIES = drive._DOWNLOAD_SUMMARIES_FILENAME
_FILES = (_EVENTS, _SUMMARIES)
_LIMIT = 32 * 1024 * 1024


def _read(path):
    with path.open("rb") as stream:
        body = stream.read(_LIMIT + 1)
    if len(body) > _LIMIT:
        raise ValueError("Drive download history exceeds the local adoption limit; retain it for offline import")
    return body


def _summary(body):
    doc = json.loads(body)
    if (not isinstance(doc, dict) or doc.get("schema") != drive._DOWNLOAD_STORE_SCHEMA or doc.get("v") != 1
            or not isinstance(doc.get("summaries"), dict)
            or any(not re.fullmatch(r"[a-f0-9]{64}", k) or not isinstance(v, dict)
                   for k, v in doc["summaries"].items())
            or not isinstance(doc.get("adopted_journals", []), list)):
        raise ValueError("Unrecognized Drive download summaries; inspect the retained journal")
    return doc


def _events(body):
    rows = [json.loads(line) for line in body.splitlines() if line.strip()]
    for row in rows:
        if (not isinstance(row, dict) or row.get("schema") != "adaos.drive.public_download_event.v1"
                or not re.fullmatch(r"[0-9a-f]{16}", str(row.get("id", "")))
                or not re.fullmatch(r"[0-9a-f]{64}", str(row.get("public_token_hash", "")))
                or not isinstance(row.get("epoch"), (int, float))):
            raise ValueError("Unrecognized Drive download event; inspect the retained journal")
    return rows


def _adopt(owner, lifecycle, source, area, *, node_owned=False):
    storage = ApplicationRecoveryStorage(lifecycle.private)
    source = storage.path(source)
    receipt = storage.path(area / "receipt.json")
    if not source.exists() and not receipt.exists():
        return
    with mutation_lock(drive._download_state_dir(owner) / ".downloads.lock"):
        entries = list(source.iterdir()) if source.exists() else []
        if any(p.name not in _FILES or not storage.path(p).is_file() for p in entries):
            raise ValueError("Unexpected file in legacy Drive download history; inspect it before adoption")
        observed = {p.name: _read(p) for p in entries}
        if receipt.exists():
            saved = json.loads(_read(receipt))
            if saved.get("source") != str(source):
                raise ValueError("Drive adoption recovery belongs to a different source")
            digests = saved["digests"]
            if not set(digests).issubset(_FILES):
                raise ValueError("Invalid Drive adoption recovery inventory")
            original = {name: _read(storage.path(area / name)) for name in digests}
            if (any(hashlib.sha256(body).hexdigest() != digests[n] for n, body in original.items())
                    or any(original.get(n) != body for n, body in observed.items())):
                raise ValueError("Drive download history changed since its recovery copy was taken")
            if saved.get("status") == "completed" and not observed:
                return
        else:
            if not observed:
                return
            original = observed
            digests = {name: hashlib.sha256(body).hexdigest() for name, body in original.items()}
            saved = {"source": str(source), "digests": digests, "status": "prepared"}

        # Drive's normal writers take this same lock. The marker is committed
        # with the summaries so a later download survives a crash and replay.
        journal_id = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()
        node_store = drive._node_download_root(owner) if node_owned and not drive._download_root_override() else None
        destination = node_store or drive._download_skill_root(owner)
        if source.resolve() == destination.resolve():
            raise ValueError("Drive history is already at the proposed adoption source")
        event_path, summary_path = (storage.path(destination / name) for name in _FILES)
        if (not event_path.exists() or not summary_path.exists()) and drive._download_legacy_store_path(owner).exists():
            raise ValueError("Import the existing node Drive download store before adopting another journal")
        old_events = _events(original.get(_EVENTS, b""))
        events = _events(_read(event_path)) if event_path.exists() else []
        by_id = {}
        for event in events:
            prior = by_id.setdefault(event["id"], event)
            if prior != event:
                raise ValueError("Conflicting Drive event identity; reconcile the two retained journals")
        added = []
        for event in old_events:
            if event["id"] not in by_id:
                by_id[event["id"]] = event
                added.append(event)
            elif by_id[event["id"]] != event:
                raise ValueError("Conflicting Drive event identity; reconcile the two retained journals")
        doc = _summary(_read(summary_path)) if summary_path.exists() else drive._empty_download_summary_store()
        historical = _summary(original[_SUMMARIES])["summaries"] if _SUMMARIES in original else {}
        markers = doc.setdefault("adopted_journals", [])
        if journal_id not in markers:
            for token_hash, values in historical.items():
                if doc["summaries"].setdefault(token_hash, values) != values:
                    raise ValueError("Overlapping Drive summaries require reconciliation; both journals are retained")
            markers.append(journal_id)
        if not receipt.exists():
            with reserve_recovery(storage, receipt, sum(map(len, original.values())) + 65536):
                for name, body in original.items():
                    backup = storage.path(area / name)
                    if backup.exists() and _read(backup) != body:
                        raise ValueError("Existing Drive recovery copy differs from its source")
                    atomic_write_bytes(backup, body)
                atomic_write_json(receipt, saved)
        atomic_write_json(summary_path, doc)
        if added:
            combined = sorted(events + added, key=lambda event: event["epoch"])
            atomic_write_bytes(event_path, b"".join(
                json.dumps(event, ensure_ascii=False).encode("utf-8") + b"\n" for event in combined))
        if node_store is not None:
            owner_record = storage.path(drive._node_download_owner_record(owner))
            if not owner_record.is_file():
                atomic_write_json(owner_record, {"schema": "adaos.drive.download_owner.v1", "scope": "node"})
        for name, body in observed.items():
            path = storage.path(source / name)
            if _read(path) != body or _read(storage.path(area / name)) != body:
                raise ValueError("Drive recovery verification failed before retiring its historical copy")
            path.unlink()
        if source.is_dir():
            source.rmdir()
        atomic_write_json(receipt, {**saved, "status": "completed"})


def adopt_desktop_downloads(owner, lifecycle):
    if lifecycle.application_id == "web_desktop":
        for component in lifecycle.components:
            if component.component_ref == "skill:web_desktop_runtime_skill" and component.stable_root is not None:
                _adopt(owner, lifecycle, component.stable_root / "files/public_downloads",
                       lifecycle.recovery / "drive-public-downloads")
    return {"ok": True}


def adopt_application_downloads(owner, lifecycle):
    """Keep the node's download history outside versioned application data."""
    if lifecycle.application_id == "web_desktop":
        return adopt_desktop_downloads(owner, lifecycle)
    if lifecycle.application_id == "adaos_drive":
        for component in lifecycle.components:
            if component.component_ref != "skill:adaos_drive":
                continue
            stable = component.stable_root
            previous_beta = component.beta_source_root
            for label, root in (("stable", stable), ("previous-beta", previous_beta)):
                if root is not None and (label == "stable" or root != stable):
                    _adopt(owner, lifecycle, root / "files/public_downloads",
                           lifecycle.recovery / f"drive-node-downloads-{label}", node_owned=True)
    return {"ok": True}
