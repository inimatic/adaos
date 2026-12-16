"""Durable browser-safe observations, not another lifecycle authority."""
from __future__ import annotations

import base64
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from adaos.domain.artifact_release import canonical_payload_digest


_DIGEST_LOOKUP_BATCH_SIZE = 200


@dataclass(frozen=True, slots=True)
class LifecycleEventCut:
    journal: tuple[str, int]
    facts: dict[str, dict]


def _journal_cut(db: sqlite3.Connection) -> tuple[str, int] | None:
    return db.execute("""
        SELECT identity,(SELECT COALESCE(MAX(sequence),0) FROM events)
        FROM observation_cut WHERE singleton=1
        """).fetchone()


def _prepare(observations: Iterable[tuple[str, dict]]) -> list[tuple[str, str, dict]]:
    return [(application_id, canonical_payload_digest(observation), observation)
            for application_id, observation in observations]


class LifecycleEvents:
    def __init__(self, state: Path):
        self.path = Path(state) / "applications/lifecycle-observations.sqlite3"

    def record(self, application_id: str, observation: dict, *, observed_at: str) -> bool:
        """Persist only when semantic facts change, including clock-only expiry."""
        return bool(self.record_batch(((application_id, observation),), observed_at=observed_at))

    def record_batch(self, observations: Iterable[tuple[str, dict]], *, observed_at: str) -> int:
        """Commit one observer cut without a connection/schema pass per Application."""
        prepared = _prepare(observations)
        if not prepared:
            return 0
        changed, _ = self._commit(prepared, observed_at=observed_at)
        return changed

    def observe_cut(
        self, facts: dict[str, dict], previous: LifecycleEventCut | None, *, observed_at: str,
    ) -> tuple[int, LifecycleEventCut | None]:
        """Compare current facts against the previous committed observation."""
        if not facts:
            return 0, None
        if previous is None:
            changed, journal = self._commit(_prepare(facts.items()), observed_at=observed_at)
        else:
            delta = [(application_id, fact) for application_id, fact in facts.items()
                     if previous.facts.get(application_id) != fact]
            if not delta and self._read_cut() == previous.journal:
                return 0, LifecycleEventCut(previous.journal, facts)
            changed, journal = self._commit(
                _prepare(delta), observed_at=observed_at, expected=previous.journal, current_facts=facts,
            )
        return changed, LifecycleEventCut(journal, facts)

    def _read_cut(self) -> tuple[str, int] | None:
        if not self.path.is_file():
            return None
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
                return _journal_cut(db)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            return None

    def _commit(
        self, prepared: list[tuple[str, str, dict]], *, observed_at: str,
        expected: tuple[str, int] | None = None, current_facts: dict[str, dict] | None = None,
    ) -> tuple[int, tuple[str, int]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        changed = 0
        with closing(sqlite3.connect(self.path, timeout=.25)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS observations(application_id TEXT PRIMARY KEY,digest TEXT NOT NULL,payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS events(sequence INTEGER PRIMARY KEY AUTOINCREMENT,application_id TEXT NOT NULL,payload TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS lifecycle_events_by_application ON events(application_id,sequence)")
            db.execute("CREATE TABLE IF NOT EXISTS observation_cut(singleton INTEGER PRIMARY KEY,identity TEXT NOT NULL)")
            cut = _journal_cut(db)
            if cut is None:
                db.execute("INSERT INTO observation_cut VALUES(1,?)", (uuid4().hex,))
                cut = _journal_cut(db)
                assert cut is not None
            if current_facts is not None and cut != expected:
                # Another observer has committed after this worker's last
                # read. Match all current facts to the durable journal again.
                prepared = _prepare(current_facts.items())
            application_ids = tuple(dict.fromkeys(application_id for application_id, _, _ in prepared))
            previous_digests = {}
            for offset in range(0, len(application_ids), _DIGEST_LOOKUP_BATCH_SIZE):
                batch = application_ids[offset:offset + _DIGEST_LOOKUP_BATCH_SIZE]
                placeholders = ",".join("?" for _ in batch)
                previous_digests.update(db.execute(
                    f"SELECT application_id,digest FROM observations WHERE application_id IN ({placeholders})", batch,
                ))
            for application_id, digest, observation in prepared:
                if previous_digests.get(application_id) == digest:
                    continue
                payload = {"schema": "adaos.application.lifecycle_event.v1", "application_id": application_id,
                           "observed_at": observed_at, "observation": observation}
                raw = json.dumps(payload)
                db.execute("INSERT INTO events(application_id,payload) VALUES (?,?)", (application_id, raw))
                db.execute("INSERT OR REPLACE INTO observations VALUES (?,?,?)", (application_id, digest, raw))
                previous_digests[application_id] = digest
                changed += 1
            if changed:
                cut = _journal_cut(db)
                assert cut is not None
            return changed, cut

    def poll(self, *, application_id: str | None = None, cursor: str | None = None, limit: int = 50) -> dict:
        after = 0
        if cursor:
            try:
                token = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
                if token.get("stream") != "application_lifecycle" or type(token.get("after")) is not int or token["after"] < 0:
                    raise ValueError()
                after = token["after"]
            except Exception:
                raise ValueError("Invalid lifecycle event cursor") from None
        if not self.path.is_file():
            return {"schema": "adaos.application.lifecycle_event_page.v1", "events": [], "cursor": cursor,
                    "observation_cursor": cursor, "invalidates": []}
        size = max(1, min(int(limit), 200))
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=.25)) as db:
            query = "SELECT sequence,payload FROM events WHERE sequence>?"
            params = [after]
            if application_id:
                query += " AND application_id=?"
                params.append(application_id)
            rows = db.execute(query + " ORDER BY sequence LIMIT ?", (*params, size)).fetchall()
            # Projection consumers reread current authority, so they may
            # coalesce historical events at this boundary. Journal consumers
            # keep using the ordinary cursor and receive every retained event.
            head_query = "SELECT MAX(sequence) FROM events"
            head = db.execute(head_query + (" WHERE application_id=?" if application_id else ""),
                              (application_id,) if application_id else ()).fetchone()[0]
        events = [{**json.loads(raw), "sequence": seq, "event_id": f"application-lifecycle:{seq}"} for seq, raw in rows]
        if rows:
            cursor = base64.urlsafe_b64encode(json.dumps({"stream": "application_lifecycle", "after": rows[-1][0]}).encode()).decode().rstrip("=")
        observation_cursor = base64.urlsafe_b64encode(json.dumps({
            "stream": "application_lifecycle", "after": max(after, head or 0)}).encode()).decode().rstrip("=")
        return {"schema": "adaos.application.lifecycle_event_page.v1", "events": events, "cursor": cursor,
                "observation_cursor": observation_cursor, "invalidates": [
                    "applications.catalog", "applications.detail", "applications.lifecycle"] if events else []}
