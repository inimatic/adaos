"""Rebuildable subnet index of public operation metadata. Journals own execution."""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import uuid


PAGE_SIZE = 64
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}\Z")
_KINDS = {"publish_beta", "publish_stable", "accept_stable", "automatic_update", "update", "install",
           "automatic_update_run", "core_update", "maintenance", "continuation", "workflow"}
_STATUSES = {"queued", "running", "input_required", "reconciling", "completed", "failed", "cancelled", "unknown"}
_ACTIVE = ("queued", "running", "input_required", "reconciling", "unknown")
_STAGES = {"queued", "testing", "verification", "publishing", "confirming", "completed",
           "protect_and_adopt_data", "adopt_configuration", "publish_verify", "confirm_stable_channel",
           "planned", "applying", "reconciling", "retrying", "blocked", "waiting", "checkpointed"}
_KEYS = {"node_id", "operation_id", "application_id", "webspace_id", "kind", "status", "stage",
         "revision", "started_at", "updated_at", "release_digest", "version", "execution"}


def _identifier(value):
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _count(value):
    return type(value) is int and 0 <= value < 2**63 - 1


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Invalid operation time")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("An operation timestamp needs its time zone")


def validate_metadata(row):
    if not isinstance(row, dict) or row.keys() - _KEYS:
        raise ValueError("Unrecognized operation metadata")
    for key in ("node_id", "operation_id"):
        if not _identifier(row.get(key)):
            raise ValueError(f"Invalid operation {key}")
    for key in ("application_id", "webspace_id", "version"):
        if key in row and not _identifier(row[key]):
            raise ValueError(f"Invalid operation {key}")
    if (row.get("kind") not in _KINDS or row.get("status") not in _STATUSES
            or not _count(row.get("revision")) or ("stage" in row and row["stage"] not in _STAGES)):
        raise ValueError("Invalid operation state")
    if "release_digest" in row and not _DIGEST.fullmatch(str(row["release_digest"])):
        raise ValueError("Invalid release identity")
    if "execution" in row:
        from adaos.domain.execution import EXECUTION_STATUSES

        execution = row["execution"]
        if (row["kind"] != "continuation" or not isinstance(execution, dict)
                or execution.keys() - {"attempt_id", "provider_id", "skill_ref", "status", "rss_bytes", "cpu_seconds"}
                or not _identifier(execution.get("attempt_id")) or not _identifier(execution.get("provider_id"))
                or "skill_ref" in execution and (not _identifier(execution["skill_ref"]) or not execution["skill_ref"].startswith("skill:"))
                or not isinstance(execution.get("status"), str) or execution["status"] not in EXECUTION_STATUSES):
            raise ValueError("Invalid continuation execution observation")
        if "rss_bytes" in execution and not _count(execution["rss_bytes"]):
            raise ValueError("Invalid execution resident memory")
        cpu = execution.get("cpu_seconds", 0)
        if type(cpu) not in {int, float} or not 0 <= cpu < 2**63 or not math.isfinite(cpu):
            raise ValueError("Invalid execution CPU time")
    _timestamp(row.get("updated_at"))
    _timestamp(row.get("started_at"))


class OperationRegistry:
    def __init__(self, state_dir, subnet_id, node_id):
        if not _identifier(subnet_id) or not _identifier(node_id):
            raise ValueError("Operation registry needs a bound node and subnet")
        self.state = Path(state_dir)
        self.subnet_id = subnet_id
        self.node_id = node_id
        self.path = self.state / "operation_registry" / (hashlib.sha256(subnet_id.encode()).hexdigest() + ".sqlite3")

    @classmethod
    def from_context(cls, ctx):
        from adaos.services.storage.owner_protocol import registry_for_context

        state, subnet, node = ctx.paths.state_dir(), ctx.config.subnet_id, ctx.config.node_id
        remote = registry_for_context(state, subnet, node)
        return remote if remote is not None else cls(state, subnet, node)

    @contextmanager
    def connect(self, *, timeout=5):
        from adaos.services.storage.owner_protocol import selected, StorageOwnerUnavailable

        if selected(self.state, self.subnet_id):
            raise StorageOwnerUnavailable("operation_index_legacy_backend_retired")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=timeout)) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS operations (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT, node TEXT NOT NULL, id TEXT NOT NULL,
                        revision INTEGER NOT NULL, status TEXT NOT NULL, updated TEXT NOT NULL,
                        webspace TEXT, body TEXT NOT NULL, UNIQUE(node,id,revision));
                    CREATE TABLE IF NOT EXISTS heads (node TEXT, id TEXT, seq INTEGER NOT NULL,
                        PRIMARY KEY(node,id));
                    CREATE INDEX IF NOT EXISTS operations_status ON operations(status,updated);
                    CREATE INDEX IF NOT EXISTS operations_origin ON operations(node,seq);
                    CREATE TABLE IF NOT EXISTS cursors (name TEXT PRIMARY KEY, epoch TEXT NOT NULL, value INTEGER NOT NULL);
                """)
                with db:
                    db.execute("INSERT OR IGNORE INTO cursors VALUES ('identity',?,0)", (uuid.uuid4().hex,))
                    db.execute("PRAGMA user_version=1")
            yield db

    @staticmethod
    def begin_write(db):
        db.execute("BEGIN IMMEDIATE")

    @contextmanager
    def read_connection(self):
        with self.connect() as db:
            db.execute("BEGIN")
            try:
                yield db
            finally:
                db.rollback()

    def project_continuation_events(self, path, limit=PAGE_SIZE):
        from .continuation_observation import project_events
        return project_events(self, path, limit)

    def project_core_update_events(self, last_write):
        from .core_update_observation import catch_up
        return catch_up(self, last_write)

    @staticmethod
    def cursor(db, name):
        row = db.execute("SELECT epoch,value FROM cursors WHERE name=?", (name,)).fetchone()
        return {"epoch": row[0], "seq": row[1]} if row else {"epoch": "", "seq": 0}

    @staticmethod
    def advance(db, name, epoch, seq):
        db.execute("INSERT OR REPLACE INTO cursors VALUES (?,?,?)", (name, epoch, seq))

    @staticmethod
    def store(db, row):
        validate_metadata(row)
        data = json.dumps(row, sort_keys=True, separators=(",", ":"))
        key = (row["node_id"], row["operation_id"])
        prior = db.execute("SELECT body FROM operations WHERE node=? AND id=? AND revision=?",
                           (*key, row["revision"])).fetchone()
        if prior:
            if prior[0] != data:
                raise ValueError("Operation revision conflicts with its recorded metadata")
            return
        record = db.execute("INSERT INTO operations(node,id,revision,status,updated,webspace,body) VALUES(?,?,?,?,?,?,?)",
                   (row["node_id"], row["operation_id"], row["revision"], row["status"],
                    row["updated_at"], row.get("webspace_id"), data))
        db.execute("""INSERT INTO heads VALUES(?,?,?) ON CONFLICT(node,id) DO UPDATE SET seq=excluded.seq
                      WHERE (SELECT revision FROM operations WHERE seq=heads.seq) < ?""",
                   (*key, record.lastrowid, row["revision"]))

    def store_many(self, db, rows):
        for row in rows:
            self.store(db, row)

    def snapshot(self, *, webspace_id=None, limit=50):
        with self.read_connection() as db:
            rows = db.execute("""SELECT body FROM heads h JOIN operations o ON o.seq=h.seq
                WHERE (? IS NULL OR webspace IS NULL OR webspace=?)
                ORDER BY status IN (?,?,?,?,?) DESC, updated DESC, o.node, o.id LIMIT ?""",
                (webspace_id, webspace_id, *_ACTIVE, max(1, min(200, int(limit))))).fetchall()
            return {"schema": "adaos.operations.snapshot.v1", "items": [json.loads(row[0]) for row in rows],
                    "subnet_id": self.subnet_id, "revision": db.execute("SELECT COALESCE(MAX(seq),0) FROM operations").fetchone()[0]}

    def history(self, node_id, operation_id, *, webspace_id=None, after_revision=-1, limit=50):
        with self.read_connection() as db:
            rows = db.execute("""SELECT body FROM operations WHERE node=? AND id=? AND revision>?
                AND (? IS NULL OR webspace IS NULL OR webspace=?) ORDER BY revision LIMIT ?""",
                (node_id, operation_id, after_revision, webspace_id, webspace_id, max(1,min(200,int(limit))))).fetchall()
            return [json.loads(row[0]) for row in rows]

    def project_application_events(self, limit=PAGE_SIZE):
        from .application_operation_projection import application_metadata
        parent = self.state / "applications" / "operation_events"
        # Older projections consumed source Trial events without indexing them.
        # Catch them up in bounded pages after current operations are visible.
        history = "applications:source-trial-history"
        with self.read_connection() as db:
            current = self.cursor(db, "applications")
            saved = self.cursor(db, history)
        historical = not (parent / f"{current['seq'] + 1:020d}.json").is_file()
        if historical and saved["epoch"] and saved["seq"] >= int(saved["epoch"]):
            return 0
        effective_saved = saved if saved["epoch"] else {"epoch": str(current["seq"]), "seq": 0}
        start = current["seq"]
        if historical:
            start = effective_saved["seq"]
            limit = min(limit, int(effective_saved["epoch"]) - start)
        # Source journal I/O and pure projection do not hold a database
        # connection or block the domain's committed sequence lock.
        end = start
        pending = []
        for seq in range(start + 1, start + limit + 1):
            try:
                event = json.loads((parent / f"{seq:020d}.json").read_bytes())
            except FileNotFoundError:
                break
            if event["sequence"] != seq:
                raise ValueError("Application journal sequence mismatch")
            operation = event["operation"]
            if not historical or operation.get("action") == "create_trial":
                row = application_metadata(operation, self.node_id, self.subnet_id)
                if row is not None:
                    pending.append(row)
            end = seq
        with self.connect() as db, db:
            self.begin_write(db)
            if self.cursor(db, "applications") != current or self.cursor(db, history) != saved:
                return 0
            if not saved["epoch"]:
                self.advance(db, history, effective_saved["epoch"], 0)
            if limit > 0:
                self.store_many(db, pending)
                if historical:
                    self.advance(db, history, effective_saved["epoch"], end)
                else:
                    self.advance(db, "applications", "", end)
        return end - start

    def _page(self, db, since, peer, *, upstream):
        epoch = self.cursor(db, "identity")["epoch"]
        start = since["seq"] if since["epoch"] == epoch else 0
        predicate = "node=?" if upstream else "node<>?"
        rows = db.execute(f"SELECT seq,body FROM operations WHERE seq>? AND {predicate} ORDER BY seq LIMIT ?",
                          (start, self.node_id if upstream else peer, PAGE_SIZE)).fetchall()
        return {"epoch": epoch, "start": start, "seq": rows[-1][0] if rows else start,
                "rows": [json.loads(row[1]) for row in rows]}

    def local_page(self, db, cursor):
        return self._page(db, cursor, self.node_id, upstream=True)

    def _ingest(self, db, peer, page, *, upstream):
        if not isinstance(page, dict) or not isinstance(page.get("rows"), list) or len(page["rows"]) > PAGE_SIZE:
            raise ValueError("Invalid operation page")
        epoch, start, end = page.get("epoch"), page.get("start"), page.get("seq")
        if (not isinstance(epoch, str) or not re.fullmatch("[0-9a-f]{32}", epoch) or
                not _count(start) or not _count(end) or end < start or
                (end == start) != (not page["rows"]) or end - start < len(page["rows"])):
            raise ValueError("Invalid operation cursor")
        cursor = self.cursor(db, "read:" + peer)
        if start != (cursor["seq"] if epoch == cursor["epoch"] else 0):
            return cursor
        for row in page["rows"]:
            validate_metadata(row)
            if (upstream and row["node_id"] != peer) or row["node_id"] == self.node_id:
                raise ValueError("Operation origin differs from the admitted owner")
        self.store_many(db, page["rows"])
        if cursor != {"epoch": epoch, "seq": end}:
            self.advance(db, "read:" + peer, epoch, end)
        return {"epoch": epoch, "seq": end}

    def request(self, hub):
        with self.read_connection() as db:
            return {"t": "operations.exchange", "seen": self.cursor(db, "read:" + hub),
                    "page": self.local_page(db, self.cursor(db, "sent:" + hub))}

    def respond(self, peer, request):
        seen = request.get("seen")
        if not isinstance(seen, dict) or not _count(seen.get("seq")) or not isinstance(seen.get("epoch"), str):
            raise ValueError("Invalid operation acknowledgement")
        with self.connect() as db, db:
            self.begin_write(db)
            ack = self._ingest(db, peer, request.get("page"), upstream=True)
            return {"t": "operations.exchange.ack", "accepted": ack,
                    "page": self._page(db, seen, peer, upstream=False)}

    def acknowledge(self, hub, response):
        with self.connect() as db, db:
            self.begin_write(db)
            ack = response.get("accepted")
            if not isinstance(ack, dict) or not _count(ack.get("seq")):
                raise ValueError("Invalid operation acknowledgement")
            if ack.get("epoch") == self.cursor(db, "identity")["epoch"]:
                self.advance(db, "sent:" + hub, ack["epoch"], ack["seq"])
            else:
                self.advance(db, "sent:" + hub, "", 0)
            self._ingest(db, hub, response.get("page"), upstream=False)
