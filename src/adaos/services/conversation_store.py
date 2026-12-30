from __future__ import annotations

from typing import Any, Mapping, Sequence
from contextlib import nullcontext
import hashlib
import json
import re
import sqlite3
import time
import uuid

from adaos.services.agent_context import get_ctx
from adaos.services.conversation_action_semantics import validate_effect_assertion
from adaos.services import conversation_interaction_updates as interaction_updates


_CONVERSATION_SCHEMA_VERSION = 9


def _publish_interaction_projection_invalidation(kind: str) -> None:
    """Best-effort content-free signal; readers re-enter through ACL queries."""

    try:
        from adaos.domain import Event

        ctx = get_ctx()
        bus = getattr(ctx, "bus", None)
        if bus is None:
            return
        bus.publish(
            Event(
                type=str(kind),
                source="conversation_store",
                ts=time.time(),
                payload={
                    "schema": "adaos.conversation.interaction_invalidation.v1",
                    "projection": "canonical_pending_actions",
                },
            )
        )
    except Exception:
        # Persistence is authoritative. A disconnected or unavailable push
        # channel is recovered by the next bounded canonical read.
        return


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS conversation_schema_meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        version INTEGER NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_conversations (
        conversation_id TEXT PRIMARY KEY,
        webspace_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'conversation',
        owner TEXT NOT NULL,
        title TEXT,
        active_agent_id TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        retention_class TEXT NOT NULL DEFAULT 'normal',
        retention_until REAL,
        redaction_state TEXT NOT NULL DEFAULT 'active',
        redacted_at REAL,
        redaction_reason TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        initiator_json TEXT NOT NULL DEFAULT '{}',
        policy_json TEXT NOT NULL DEFAULT '{}',
        meta_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_dialog_channels (
        webspace_id TEXT NOT NULL,
        channel_id TEXT NOT NULL,
        label TEXT,
        owner TEXT,
        conversation_id TEXT,
        active_agent_id TEXT,
        default_skill TEXT,
        default_tool TEXT,
        route_id TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        updated_at REAL NOT NULL,
        policy_json TEXT NOT NULL DEFAULT '{}',
        meta_json TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (webspace_id, channel_id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_active_dialog_channels (
        webspace_id TEXT PRIMARY KEY,
        channel_id TEXT NOT NULL,
        conversation_id TEXT,
        active_agent_id TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        updated_at REAL NOT NULL,
        meta_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_transport_dialog_focus (
        scope_ref TEXT PRIMARY KEY,
        webspace_id TEXT NOT NULL,
        updated_at REAL NOT NULL,
        payload_json TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_dialog_frames (
        webspace_id TEXT PRIMARY KEY,
        frame_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'slot_collection',
        state TEXT NOT NULL DEFAULT 'collecting',
        owner TEXT,
        conversation_id TEXT,
        slots_json TEXT NOT NULL DEFAULT '{}',
        required_slots_json TEXT NOT NULL DEFAULT '[]',
        validation_json TEXT NOT NULL DEFAULT '{}',
        policy_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL,
        meta_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_agent_registry (
        agent_id TEXT PRIMARY KEY,
        label TEXT NOT NULL,
        owner TEXT NOT NULL,
        channel_id TEXT,
        skill_id TEXT,
        kind TEXT NOT NULL DEFAULT 'agent',
        character_id TEXT,
        aliases_json TEXT NOT NULL DEFAULT '[]',
        gender TEXT,
        voice TEXT,
        icon TEXT,
        voice_profile_json TEXT NOT NULL DEFAULT '{}',
        source TEXT NOT NULL DEFAULT 'runtime',
        status TEXT NOT NULL DEFAULT 'active',
        updated_at REAL NOT NULL,
        policy_json TEXT NOT NULL DEFAULT '{}',
        meta_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_messages (
        message_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        thread_id TEXT,
        seq INTEGER NOT NULL,
        webspace_id TEXT NOT NULL,
        channel_id TEXT,
        owner TEXT,
        actor_id TEXT,
        actor_label TEXT,
        actor_icon TEXT,
        role TEXT NOT NULL,
        text TEXT NOT NULL,
        route_id TEXT,
        ts REAL NOT NULL,
        request_id TEXT,
        turn_trace_id TEXT,
        idempotency_key TEXT,
        retention_class TEXT NOT NULL DEFAULT 'normal',
        retention_until REAL,
        redaction_state TEXT NOT NULL DEFAULT 'active',
        redacted_at REAL,
        redaction_reason TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        UNIQUE (conversation_id, seq),
        UNIQUE (conversation_id, idempotency_key)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_inference_turns (
        source_id TEXT PRIMARY KEY, reply_id TEXT NOT NULL UNIQUE,
        job_id TEXT NOT NULL, step INTEGER NOT NULL, reason TEXT NOT NULL, revision INTEGER NOT NULL,
        opened_at REAL NOT NULL, language TEXT NOT NULL, principal TEXT NOT NULL,
        pid INTEGER NOT NULL, birth INTEGER NOT NULL, route_json TEXT,
        external_id TEXT, delivered_revision INTEGER NOT NULL DEFAULT 0, web_revision INTEGER NOT NULL DEFAULT 0,
        inflight_json TEXT, next_at REAL NOT NULL, lease_token TEXT, lease_until REAL NOT NULL DEFAULT 0,
        delivery_done INTEGER NOT NULL DEFAULT 0, abandoned_since REAL, delivery_outcome TEXT,
        recovery_json TEXT, observe_after REAL NOT NULL DEFAULT 0
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_inference_due
        ON conversation_inference_turns(delivery_done,next_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_transport_ingress (
        idempotency_key TEXT PRIMARY KEY,
        transport TEXT NOT NULL,
        event_id TEXT,
        payload_digest TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'claimed',
        claimed_at REAL NOT NULL,
        dispatched_at REAL,
        meta_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_images (
        ref TEXT PRIMARY KEY,
        content BLOB NOT NULL,
        expires_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_threads (
        thread_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        title TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        created_by_json TEXT NOT NULL DEFAULT '{}',
        meta_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_threads_conversation
    ON conversation_threads(conversation_id, updated_at);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_messages_conversation_seq
    ON conversation_messages(conversation_id, seq);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_messages_webspace_channel
    ON conversation_messages(webspace_id, channel_id, seq);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_memory_items (
        memory_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        owner TEXT NOT NULL,
        subject_id TEXT,
        key TEXT,
        text TEXT,
        value_json TEXT NOT NULL DEFAULT '{}',
        confidence REAL,
        consent_state TEXT NOT NULL DEFAULT 'unknown',
        retention_class TEXT NOT NULL DEFAULT 'normal',
        retention_until REAL,
        redaction_state TEXT NOT NULL DEFAULT 'active',
        redacted_at REAL,
        redaction_reason TEXT,
        policy_json TEXT NOT NULL DEFAULT '{}',
        source_ref_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_memory_scope_owner_subject
    ON conversation_memory_items(scope, owner, subject_id);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_turn_traces (
        turn_trace_id TEXT PRIMARY KEY,
        conversation_id TEXT,
        message_id TEXT,
        webspace_id TEXT NOT NULL,
        channel_id TEXT,
        agent_id TEXT,
        selected_tool TEXT,
        policy_decision_json TEXT NOT NULL DEFAULT '{}',
        renderer_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'started',
        summary TEXT,
        retention_class TEXT NOT NULL DEFAULT 'normal',
        retention_until REAL,
        redaction_state TEXT NOT NULL DEFAULT 'active',
        redacted_at REAL,
        redaction_reason TEXT,
        created_at REAL NOT NULL,
        completed_at REAL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_segments (
        segment_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        thread_id TEXT,
        start_seq INTEGER NOT NULL,
        end_seq INTEGER NOT NULL,
        message_count INTEGER NOT NULL,
        summary TEXT NOT NULL,
        source_refs_json TEXT NOT NULL DEFAULT '[]',
        retention_class TEXT NOT NULL DEFAULT 'normal',
        redaction_state TEXT NOT NULL DEFAULT 'active',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE(conversation_id, thread_id, start_seq, end_seq)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_segments_conversation_range
    ON conversation_segments(conversation_id, thread_id, start_seq, end_seq);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_segment_summary_jobs (
        job_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        thread_id TEXT,
        status TEXT NOT NULL DEFAULT 'queued',
        segment_size INTEGER NOT NULL DEFAULT 40,
        priority INTEGER NOT NULL DEFAULT 100,
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        available_at REAL NOT NULL,
        last_error TEXT,
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_segment_jobs_status
    ON conversation_segment_summary_jobs(status, available_at, priority, created_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_audit_events (
        audit_event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        action TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'completed',
        conversation_id TEXT,
        actor_owner TEXT,
        actor_id TEXT,
        reason TEXT,
        counts_json TEXT NOT NULL DEFAULT '{}',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_audit_conversation_created
    ON conversation_audit_events(conversation_id, created_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_development_changes (
        change_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        thread_id TEXT,
        topic_id TEXT,
        status TEXT NOT NULL DEFAULT 'accepted',
        source_message_ids_json TEXT NOT NULL DEFAULT '[]',
        source_refs_json TEXT NOT NULL DEFAULT '{}',
        artifact_refs_json TEXT NOT NULL DEFAULT '[]',
        revision_refs_json TEXT NOT NULL DEFAULT '[]',
        commit_refs_json TEXT NOT NULL DEFAULT '[]',
        result_message_id TEXT,
        request_id TEXT,
        model TEXT,
        summary TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        meta_json TEXT NOT NULL DEFAULT '{}'
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_development_changes_topic
    ON conversation_development_changes(topic_id, updated_at);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_development_changes_conversation
    ON conversation_development_changes(conversation_id, thread_id, updated_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_development_runs (
        run_id TEXT PRIMARY KEY,
        change_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        thread_id TEXT,
        topic_id TEXT,
        activity TEXT NOT NULL,
        executor TEXT NOT NULL,
        purpose TEXT NOT NULL DEFAULT 'iteration',
        adoption_status TEXT NOT NULL DEFAULT 'not_applicable',
        status TEXT NOT NULL DEFAULT 'queued',
        context_packet_digest TEXT,
        environment_ref TEXT,
        input_refs_json TEXT NOT NULL DEFAULT '[]',
        output_refs_json TEXT NOT NULL DEFAULT '[]',
        evidence_refs_json TEXT NOT NULL DEFAULT '[]',
        started_at TEXT,
        completed_at TEXT,
        error TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_development_runs_change
    ON conversation_development_runs(change_id, updated_at);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_development_runs_topic
    ON conversation_development_runs(conversation_id, topic_id, updated_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_channel_capability_profiles (
        profile_id TEXT PRIMARY KEY,
        version INTEGER NOT NULL,
        transport TEXT NOT NULL,
        client TEXT NOT NULL,
        surface TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        fresh_until TEXT,
        updated_at TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_interactions (
        interaction_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        thread_id TEXT,
        owner TEXT NOT NULL,
        status TEXT NOT NULL,
        generation INTEGER NOT NULL,
        task_ref_json TEXT,
        workflow_ref_json TEXT,
        reply_route_ref_json TEXT,
        expires_at TEXT,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        completed_at TEXT
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_interactions_pending
    ON conversation_interactions(conversation_id, status, updated_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_interaction_presentations (
        presentation_id TEXT PRIMARY KEY,
        interaction_id TEXT NOT NULL,
        interaction_generation INTEGER NOT NULL,
        profile_id TEXT NOT NULL,
        profile_version INTEGER NOT NULL,
        mode TEXT NOT NULL,
        supported INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(interaction_id, interaction_generation, profile_id, profile_version)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_presentations_interaction
    ON conversation_interaction_presentations(interaction_id, created_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_interaction_responses (
        response_id TEXT PRIMARY KEY,
        interaction_id TEXT NOT NULL,
        interaction_generation INTEGER NOT NULL,
        actor_id TEXT NOT NULL,
        status TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        supersedes_response_id TEXT,
        payload_digest TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(interaction_id, idempotency_key)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_responses_interaction
    ON conversation_interaction_responses(interaction_id, created_at);
    """,
    """CREATE INDEX IF NOT EXISTS idx_conversation_responses_actor_recent
       ON conversation_interaction_responses(actor_id, created_at DESC);""",
    """
    CREATE TABLE IF NOT EXISTS conversation_interaction_dispatches (
        dispatch_id TEXT PRIMARY KEY,
        interaction_id TEXT NOT NULL,
        interaction_generation INTEGER NOT NULL,
        response_id TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL,
        command_digest TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        lease_owner TEXT,
        lease_until REAL,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_dispatches_status
    ON conversation_interaction_dispatches(status, updated_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_interaction_message_edits (
        response_id TEXT PRIMARY KEY, copy_json TEXT NOT NULL, desired TEXT NOT NULL,
        sending TEXT, lease TEXT, due REAL, operation_key TEXT, receipt_due INTEGER DEFAULT 0
    );
    """,
    """CREATE INDEX IF NOT EXISTS idx_conversation_interaction_message_edits_due
       ON conversation_interaction_message_edits(due,response_id) WHERE due IS NOT NULL;""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_conversation_interaction_message_edits_operation
       ON conversation_interaction_message_edits(operation_key) WHERE operation_key IS NOT NULL;""",
    """
    CREATE TABLE IF NOT EXISTS conversation_interaction_retention (
        interaction_id TEXT PRIMARY KEY,
        content_retention_until REAL,
        audit_retention_until REAL,
        content_state TEXT NOT NULL DEFAULT 'active',
        redaction_receipt_id TEXT,
        updated_at REAL NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_interaction_retention_due
    ON conversation_interaction_retention(content_state, content_retention_until, audit_retention_until);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_interaction_redaction_receipts (
        receipt_id TEXT PRIMARY KEY,
        interaction_id TEXT NOT NULL,
        policy_version INTEGER NOT NULL,
        reason TEXT NOT NULL,
        actor_id TEXT,
        before_digest TEXT NOT NULL,
        after_digest TEXT NOT NULL,
        counts_json TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_interaction_redaction_receipts
    ON conversation_interaction_redaction_receipts(interaction_id, created_at);
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_intent_proposals (
        proposal_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        source_message_id TEXT NOT NULL,
        disposition TEXT NOT NULL,
        supersedes_proposal_id TEXT,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_intent_proposals_source
    ON conversation_intent_proposals(conversation_id, source_message_id, created_at);
    """,
)


_RETENTION_REDACTION_COLUMNS = (
    ("retention_class", "TEXT NOT NULL DEFAULT 'normal'"),
    ("retention_until", "REAL"),
    ("redaction_state", "TEXT NOT NULL DEFAULT 'active'"),
    ("redacted_at", "REAL"),
    ("redaction_reason", "TEXT"),
)
_MESSAGE_THREAD_COLUMNS = (("thread_id", "TEXT"),)
_SCHEMA_COLUMN_MIGRATIONS = {
    "conversation_inference_turns": (
        ("abandoned_since", "REAL"), ("delivery_outcome", "TEXT"),
        ("recovery_json", "TEXT"), ("observe_after", "REAL NOT NULL DEFAULT 0"),
    ),
    "conversation_conversations": _RETENTION_REDACTION_COLUMNS,
    "conversation_messages": _MESSAGE_THREAD_COLUMNS + _RETENTION_REDACTION_COLUMNS,
    "conversation_memory_items": _RETENTION_REDACTION_COLUMNS,
    "conversation_turn_traces": _RETENTION_REDACTION_COLUMNS,
    "conversation_development_runs": (
        ("purpose", "TEXT NOT NULL DEFAULT 'iteration'"),
        ("adoption_status", "TEXT NOT NULL DEFAULT 'not_applicable'"),
    ),
}
_POST_COLUMN_SCHEMA = (
    """
    CREATE INDEX IF NOT EXISTS idx_conversation_messages_conversation_thread_seq
    ON conversation_messages(conversation_id, thread_id, seq);
    """,
)
_ENSURED_SQL_IDS: set[tuple[int, str]] = set()
_FTS_UNAVAILABLE_SQL_IDS: set[int] = set()
_FTS_CAPABILITY_BY_SQL: dict[tuple[int, str], bool] = {}


def _schema_cache_key(sql: Any) -> tuple[int, str]:
    raw_path = getattr(sql, "_db_path", None)
    try:
        path = str(raw_path.resolve()) if raw_path is not None else ""
    except (OSError, RuntimeError):
        path = str(raw_path or "")
    return id(sql), path


def _json_dump(value: Any) -> str:
    try:
        return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True)
    except Exception:
        return "{}"


def _json_load(value: Any, fallback: Any) -> Any:
    if not isinstance(value, str) or not value:
        return fallback
    try:
        return json.loads(value)
    except Exception:
        return fallback


def _json_digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def _ensure_columns(con: sqlite3.Connection, table: str, columns: tuple[tuple[str, str], ...]) -> None:
    try:
        existing = {str(row[1]) for row in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return
    for name, ddl in columns:
        if name in existing:
            continue
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        except sqlite3.OperationalError:
            pass


def _ensure_fts(con: sqlite3.Connection) -> bool:
    token = id(con)
    if token in _FTS_UNAVAILABLE_SQL_IDS:
        return False
    try:
        con.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS conversation_messages_fts
            USING fts5(
                message_id UNINDEXED,
                conversation_id UNINDEXED,
                thread_id UNINDEXED,
                webspace_id UNINDEXED,
                channel_id UNINDEXED,
                owner UNINDEXED,
                role UNINDEXED,
                text
            )
            """
        )
        con.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS conversation_memory_fts
            USING fts5(
                memory_id UNINDEXED,
                scope UNINDEXED,
                owner UNINDEXED,
                subject_id UNINDEXED,
                key UNINDEXED,
                text
            )
            """
        )
        con.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS conversation_segments_fts
            USING fts5(
                segment_id UNINDEXED,
                conversation_id UNINDEXED,
                thread_id UNINDEXED,
                summary
            )
            """
        )
        return True
    except sqlite3.Error:
        _FTS_UNAVAILABLE_SQL_IDS.add(token)
        return False


def _sql() -> Any | None:
    try:
        return get_ctx().sql
    except Exception:
        return None


def available() -> bool:
    sql = _sql()
    return bool(sql and hasattr(sql, "connect"))


def get_transport_dialog_focus(scope_ref: str, webspace_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect(read_only=True) as con:
        row = con.execute("SELECT payload_json FROM conversation_transport_dialog_focus WHERE scope_ref=? AND webspace_id=?",
                          (scope_ref, webspace_id)).fetchone()
    return json.loads(row[0]) if row else None


def put_transport_dialog_focus(state: Mapping[str, Any]) -> None:
    if not ensure_schema():
        raise RuntimeError("transport dialog focus store is unavailable")
    with _sql().connect() as con:
        con.execute("""INSERT INTO conversation_transport_dialog_focus VALUES(?,?,?,?)
            ON CONFLICT(scope_ref) DO UPDATE SET updated_at=excluded.updated_at,payload_json=excluded.payload_json""",
            (state["focus_scope_ref"], state["webspace_id"], state["updated_at"], _json_dump(dict(state))))
        con.commit()


def clear_transport_dialog_focus(scope_ref: str) -> None:
    if not ensure_schema():
        raise RuntimeError("transport dialog focus store is unavailable")
    with _sql().connect() as con:
        con.execute("DELETE FROM conversation_transport_dialog_focus WHERE scope_ref=?", (scope_ref,))
        con.commit()


def ensure_schema(sql: Any | None = None) -> bool:
    sql = sql or _sql()
    if not sql or not hasattr(sql, "connect"):
        return False
    token = _schema_cache_key(sql)
    if token in _ENSURED_SQL_IDS:
        return True
    try:
        with sql.connect() as con:
            row = con.execute(
                "SELECT version FROM conversation_schema_meta WHERE id=1"
            ).fetchone()
        if row is not None and int(row[0]) == _CONVERSATION_SCHEMA_VERSION:
            _ENSURED_SQL_IDS.add(token)
            return True
    except (sqlite3.Error, TypeError, ValueError):
        pass
    with sql.connect() as con:
        try:
            con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        cur = con.cursor()
        for stmt in _SCHEMA:
            cur.execute(stmt)
        for table, columns in _SCHEMA_COLUMN_MIGRATIONS.items():
            _ensure_columns(con, table, columns)
        for stmt in _POST_COLUMN_SCHEMA:
            cur.execute(stmt)
        _ensure_fts(con)
        con.execute(
            """
            INSERT INTO conversation_schema_meta(id, version, updated_at)
            VALUES(1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                version=excluded.version,
                updated_at=excluded.updated_at
            """,
            (_CONVERSATION_SCHEMA_VERSION, time.time()),
        )
        con.commit()
    _ENSURED_SQL_IDS.add(token)
    return True


def _normalize_id(value: Any, fallback_prefix: str) -> str:
    token = str(value or "").strip()
    if token:
        return token
    return f"{fallback_prefix}.{uuid.uuid4().hex}"


def claim_transport_ingress(
    *,
    idempotency_key: str,
    transport: str,
    payload: Mapping[str, Any],
    event_id: str | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Claim one transport update exactly once before it can mutate dialog state.

    A claimed update is never replayed automatically, including after a process
    interruption. The sender can submit a new transport message to request a
    deliberate retry. A reused key with different content is rejected as a
    conflict instead of being rebound to another command.
    """

    key = str(idempotency_key or "").strip()
    if not key:
        raise ValueError("idempotency_key is required")
    channel = str(transport or "").strip().lower()
    if not channel:
        raise ValueError("transport is required")
    normalized = json.dumps(
        dict(payload or {}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    if not ensure_schema():
        return {
            "ok": True,
            "claimed": True,
            "durable": False,
            "idempotency_key": key,
            "payload_digest": digest,
        }
    now = time.time()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT * FROM conversation_transport_ingress WHERE idempotency_key=?",
            (key,),
        ).fetchone()
        if existing:
            con.rollback()
            row = dict(existing)
            conflict = str(row.get("payload_digest") or "") != digest
            return {
                "ok": not conflict,
                "claimed": False,
                "duplicate": not conflict,
                "conflict": conflict,
                "durable": True,
                **row,
            }
        con.execute(
            """
            INSERT INTO conversation_transport_ingress(
                idempotency_key, transport, event_id, payload_digest, status,
                claimed_at, dispatched_at, meta_json
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (
                key,
                channel,
                str(event_id or "").strip() or None,
                digest,
                "claimed",
                now,
                None,
                _json_dump(dict(meta or {})),
            ),
        )
        con.commit()
    return {
        "ok": True,
        "claimed": True,
        "durable": True,
        "idempotency_key": key,
        "transport": channel,
        "event_id": str(event_id or "").strip() or None,
        "payload_digest": digest,
        "status": "claimed",
        "claimed_at": now,
    }


def mark_transport_ingress_dispatched(idempotency_key: str) -> dict[str, Any] | None:
    key = str(idempotency_key or "").strip()
    if not key or not ensure_schema():
        return None
    now = time.time()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute(
            """
            UPDATE conversation_transport_ingress
            SET status='dispatched', dispatched_at=?
            WHERE idempotency_key=?
            """,
            (now, key),
        )
        row = con.execute(
            "SELECT * FROM conversation_transport_ingress WHERE idempotency_key=?",
            (key,),
        ).fetchone()
        con.commit()
    return dict(row) if row else None


def list_transport_ingress(
    *,
    status: str | None = None,
    limit: int = 100,
    older_than: float | None = None,
) -> list[dict[str, Any]]:
    """Return a bounded, payload-free operator projection of ingress claims.

    Transport payloads are deliberately not stored by this ledger.  The
    inspector exposes the immutable digest and bounded metadata needed to
    diagnose an interrupted dispatch without creating a replay surface.
    """

    if not ensure_schema():
        return []
    selected_status = str(status or "").strip().lower()
    clauses: list[str] = []
    params: list[Any] = []
    if selected_status:
        clauses.append("status=?")
        params.append(selected_status)
    if older_than is not None:
        clauses.append("claimed_at<=?")
        params.append(float(older_than))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(1000, int(limit))))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT idempotency_key, transport, event_id, payload_digest,
                   status, claimed_at, dispatched_at, meta_json
            FROM conversation_transport_ingress
            {where}
            ORDER BY claimed_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [
        {
            **{key: row[key] for key in row.keys() if key != "meta_json"},
            "meta": _json_load(row["meta_json"], {}),
            "payload_available": False,
            "automatic_replay_allowed": False,
        }
        for row in rows
    ]


def get_transport_ingress(idempotency_key: str) -> dict[str, Any] | None:
    key = str(idempotency_key or "").strip()
    if not key:
        return None
    records = list_transport_ingress(limit=1000)
    return next((item for item in records if item["idempotency_key"] == key), None)


def _fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_\u0410-\u042f\u0430-\u044f\u0401\u0451]+", str(query or "").lower())
    if not tokens:
        token = str(query or "").replace('"', " ").strip()
        return f'"{token}"' if token else '""'
    return " OR ".join(f'"{token}"' for token in tokens[:12])


def _message_fts_upsert(
    con: sqlite3.Connection,
    *,
    message_id: str,
    conversation_id: str,
    thread_id: str | None,
    webspace_id: str,
    channel_id: str | None,
    owner: str | None,
    role: str,
    text: str,
    replace_existing: bool = True,
) -> None:
    try:
        if not _ensure_fts(con):
            return
        if replace_existing:
            con.execute("DELETE FROM conversation_messages_fts WHERE message_id=?", (message_id,))
        con.execute(
            """
            INSERT INTO conversation_messages_fts(
                message_id, conversation_id, thread_id, webspace_id, channel_id, owner, role, text
            ) VALUES(?,?,?,?,?,?,?,?)
            """,
            (message_id, conversation_id, thread_id, webspace_id, channel_id, owner, role, text),
        )
    except sqlite3.Error:
        return


def _memory_fts_upsert(
    con: sqlite3.Connection,
    *,
    memory_id: str,
    scope: str,
    owner: str,
    subject_id: str | None,
    key: str | None,
    text: str | None,
) -> None:
    try:
        if not _ensure_fts(con):
            return
        con.execute("DELETE FROM conversation_memory_fts WHERE memory_id=?", (memory_id,))
        con.execute(
            """
            INSERT INTO conversation_memory_fts(memory_id, scope, owner, subject_id, key, text)
            VALUES(?,?,?,?,?,?)
            """,
            (memory_id, scope, owner, subject_id, key, text),
        )
    except sqlite3.Error:
        return


def _segment_fts_upsert(
    con: sqlite3.Connection,
    *,
    segment_id: str,
    conversation_id: str,
    thread_id: str | None,
    summary: str,
) -> None:
    try:
        if not _ensure_fts(con):
            return
        con.execute("DELETE FROM conversation_segments_fts WHERE segment_id=?", (segment_id,))
        con.execute(
            """
            INSERT INTO conversation_segments_fts(segment_id, conversation_id, thread_id, summary)
            VALUES(?,?,?,?)
            """,
            (segment_id, conversation_id, thread_id, summary),
        )
    except sqlite3.Error:
        return


def rebuild_search_indexes() -> dict[str, Any]:
    if not ensure_schema():
        return {"schema": "adaos.conversation.search_index_rebuild.v1", "ok": False, "status": "unavailable"}
    with _sql().connect() as con:  # type: ignore[union-attr]
        if not _ensure_fts(con):
            return {"schema": "adaos.conversation.search_index_rebuild.v1", "ok": False, "status": "fts_unavailable"}
        con.execute("DELETE FROM conversation_messages_fts")
        con.execute("DELETE FROM conversation_memory_fts")
        con.execute("DELETE FROM conversation_segments_fts")
        con.execute(
            """
            INSERT INTO conversation_messages_fts(
                message_id, conversation_id, thread_id, webspace_id, channel_id, owner, role, text
            )
            SELECT message_id, conversation_id, thread_id, webspace_id, channel_id, owner, role, text
            FROM conversation_messages
            WHERE redaction_state!='redacted'
            """
        )
        con.execute(
            """
            INSERT INTO conversation_memory_fts(memory_id, scope, owner, subject_id, key, text)
            SELECT memory_id, scope, owner, subject_id, key, text
            FROM conversation_memory_items
            WHERE redaction_state!='redacted'
            """
        )
        con.execute(
            """
            INSERT INTO conversation_segments_fts(segment_id, conversation_id, thread_id, summary)
            SELECT segment_id, conversation_id, thread_id, summary
            FROM conversation_segments
            WHERE redaction_state!='redacted'
            """
        )
        message_count = int(con.execute("SELECT COUNT(*) FROM conversation_messages_fts").fetchone()[0] or 0)
        memory_count = int(con.execute("SELECT COUNT(*) FROM conversation_memory_fts").fetchone()[0] or 0)
        segment_count = int(con.execute("SELECT COUNT(*) FROM conversation_segments_fts").fetchone()[0] or 0)
        con.commit()
    return {
        "schema": "adaos.conversation.search_index_rebuild.v1",
        "ok": True,
        "status": "rebuilt",
        "counts": {"messages": message_count, "memory": memory_count, "segments": segment_count},
    }


def search_index_health() -> dict[str, Any]:
    if not ensure_schema():
        return {"schema": "adaos.conversation.search_index_health.v1", "status": "unavailable", "fts_available": False}
    with _sql().connect() as con:  # type: ignore[union-attr]
        if not _ensure_fts(con):
            return {"schema": "adaos.conversation.search_index_health.v1", "status": "fts_unavailable", "fts_available": False}
        base_messages = int(con.execute("SELECT COUNT(*) FROM conversation_messages WHERE redaction_state!='redacted'").fetchone()[0] or 0)
        base_memory = int(con.execute("SELECT COUNT(*) FROM conversation_memory_items WHERE redaction_state!='redacted'").fetchone()[0] or 0)
        base_segments = int(con.execute("SELECT COUNT(*) FROM conversation_segments WHERE redaction_state!='redacted'").fetchone()[0] or 0)
        indexed_messages = int(con.execute("SELECT COUNT(*) FROM conversation_messages_fts").fetchone()[0] or 0)
        indexed_memory = int(con.execute("SELECT COUNT(*) FROM conversation_memory_fts").fetchone()[0] or 0)
        indexed_segments = int(con.execute("SELECT COUNT(*) FROM conversation_segments_fts").fetchone()[0] or 0)
    stale = indexed_messages != base_messages or indexed_memory != base_memory or indexed_segments != base_segments
    return {
        "schema": "adaos.conversation.search_index_health.v1",
        "status": "stale" if stale else "ok",
        "fts_available": True,
        "counts": {
            "messages": {"base": base_messages, "indexed": indexed_messages},
            "memory": {"base": base_memory, "indexed": indexed_memory},
            "segments": {"base": base_segments, "indexed": indexed_segments},
        },
    }


def search_index_capability() -> dict[str, Any]:
    """Return the FTS capability without counting the entire search corpus.

    Context assembly only needs to know whether indexed retrieval is available;
    the exact base/indexed counts belong to the diagnostics surface. Counting
    every FTS table for each chat turn held the shared SQLite connection for
    several seconds on a developed ledger and delayed both persistence and the
    agent response.
    """

    sql = _sql()
    if not sql or not ensure_schema(sql):
        return {
            "schema": "adaos.conversation.search_index_health.v1",
            "status": "unavailable",
            "fts_available": False,
            "counts_checked": False,
        }
    key = _schema_cache_key(sql)
    available = _FTS_CAPABILITY_BY_SQL.get(key)
    if available is None:
        try:
            with sql.connect() as con:
                names = {
                    str(row[0])
                    for row in con.execute(
                        """
                        SELECT name FROM sqlite_master
                        WHERE type='table' AND name IN (
                            'conversation_messages_fts',
                            'conversation_memory_fts',
                            'conversation_segments_fts'
                        )
                        """
                    )
                }
            available = names == {
                "conversation_messages_fts",
                "conversation_memory_fts",
                "conversation_segments_fts",
            }
        except sqlite3.Error:
            available = False
        _FTS_CAPABILITY_BY_SQL[key] = available
    return {
        "schema": "adaos.conversation.search_index_health.v1",
        "status": "available" if available else "fts_unavailable",
        "fts_available": bool(available),
        "counts_checked": False,
    }


def retrieval_health_report(
    conversation_id: str | None = None,
    *,
    thread_id: str | None = None,
) -> dict[str, Any]:
    if not ensure_schema():
        return {"schema": "adaos.conversation.retrieval_health.v1", "status": "unavailable"}
    cid = str(conversation_id or "").strip() or None
    clean_thread = str(thread_id or "").strip() or None
    search_health = search_index_health()
    segment_health = segment_summary_health(cid, thread_id=clean_thread) if cid else None
    job_health = segment_summary_job_health(conversation_id=cid, thread_id=clean_thread) if cid else None
    counts = _retrieval_health_counts(conversation_id=cid, thread_id=clean_thread)
    degraded_reasons: list[str] = []
    if not search_health.get("fts_available"):
        degraded_reasons.append("fts_unavailable")
    elif search_health.get("status") != "ok":
        degraded_reasons.append("search_index_stale")
    if isinstance(segment_health, Mapping) and segment_health.get("status") not in {None, "ok"}:
        degraded_reasons.append(f"segment_summary_{segment_health.get('status')}")
    if isinstance(job_health, Mapping) and job_health.get("status") in {"failed", "blocked"}:
        degraded_reasons.append(f"segment_summary_job_{job_health.get('status')}")
    return {
        "schema": "adaos.conversation.retrieval_health.v1",
        "status": "degraded" if degraded_reasons else "ok",
        "conversation_id": cid,
        "thread_id": clean_thread,
        "counts": counts,
        "search_index": search_health,
        "segment_summary": segment_health,
        "segment_summary_jobs": job_health,
        "degraded_reasons": degraded_reasons,
    }


def enqueue_segment_summary_job(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    segment_size: int = 40,
    priority: int = 100,
    max_attempts: int = 3,
    queue_limit: int = 1000,
    delay_seconds: float = 0.0,
) -> dict[str, Any]:
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id is required")
    if not ensure_schema():
        return {"schema": "adaos.conversation.segment_summary_enqueue.v1", "ok": False, "status": "unavailable"}
    clean_thread = str(thread_id or "").strip() or None
    safe_size = max(2, min(int(segment_size or 40), 200))
    safe_priority = max(0, min(int(priority or 100), 1000))
    safe_attempts = max(1, min(int(max_attempts or 3), 20))
    safe_limit = max(1, min(int(queue_limit or 1000), 10000))
    now = time.time()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        active_count = int(
            con.execute(
                "SELECT COUNT(*) FROM conversation_segment_summary_jobs WHERE status IN ('queued','running')",
            ).fetchone()[0]
            or 0
        )
        existing = con.execute(
            """
            SELECT *
            FROM conversation_segment_summary_jobs
            WHERE conversation_id=?
              AND ((thread_id IS NULL AND ? IS NULL) OR thread_id=?)
              AND status IN ('queued','running')
            ORDER BY priority ASC, created_at ASC
            LIMIT 1
            """,
            (cid, clean_thread, clean_thread),
        ).fetchone()
        if existing:
            return {
                "schema": "adaos.conversation.segment_summary_enqueue.v1",
                "ok": True,
                "status": "existing",
                "queue_depth": active_count,
                "job": _row_to_segment_summary_job(existing),
            }
        if active_count >= safe_limit:
            return {
                "schema": "adaos.conversation.segment_summary_enqueue.v1",
                "ok": False,
                "status": "queue_full",
                "queue_depth": active_count,
                "queue_limit": safe_limit,
            }
        job_id = _normalize_id(None, "segment_summary.job")
        con.execute(
            """
            INSERT INTO conversation_segment_summary_jobs(
                job_id, conversation_id, thread_id, status, segment_size, priority,
                attempts, max_attempts, available_at, result_json, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                job_id,
                cid,
                clean_thread,
                "queued",
                safe_size,
                safe_priority,
                0,
                safe_attempts,
                now + max(0.0, float(delay_seconds or 0.0)),
                "{}",
                now,
                now,
            ),
        )
        row = con.execute("SELECT * FROM conversation_segment_summary_jobs WHERE job_id=?", (job_id,)).fetchone()
        con.commit()
    return {
        "schema": "adaos.conversation.segment_summary_enqueue.v1",
        "ok": True,
        "status": "queued",
        "queue_depth": active_count + 1,
        "job": _row_to_segment_summary_job(row),
    }


def process_segment_summary_jobs(
    *,
    limit: int = 1,
    processor: Any | None = None,
) -> dict[str, Any]:
    if not ensure_schema():
        return {"schema": "adaos.conversation.segment_summary_jobs.process.v1", "ok": False, "status": "unavailable"}
    safe_limit = max(1, min(int(limit or 1), 50))
    now = time.time()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT *
            FROM conversation_segment_summary_jobs
            WHERE status='queued' AND available_at<=?
            ORDER BY priority ASC, available_at ASC, created_at ASC
            LIMIT ?
            """,
            (now, safe_limit),
        ).fetchall()
    jobs = [_row_to_segment_summary_job(row) for row in rows]
    completed = 0
    failed = 0
    requeued = 0
    processed: list[dict[str, Any]] = []
    for job in jobs:
        attempts = int(job.get("attempts") or 0) + 1
        _mark_segment_summary_job_running(str(job["job_id"]), attempts=attempts)
        try:
            result = (
                processor(job)
                if callable(processor)
                else rebuild_conversation_segments(
                    str(job["conversation_id"]),
                    thread_id=str(job.get("thread_id") or "").strip() or None,
                    segment_size=int(job.get("segment_size") or 40),
                )
            )
            if not isinstance(result, Mapping):
                result = {"ok": False, "status": "invalid_processor_result", "value": repr(result)}
        except Exception as exc:
            result = {"ok": False, "status": "exception", "error": f"{type(exc).__name__}: {exc}"}
        if bool(result.get("ok")):
            updated = _finish_segment_summary_job(str(job["job_id"]), status="completed", result=dict(result))
            completed += 1
        else:
            terminal = attempts >= int(job.get("max_attempts") or 1)
            updated = _finish_segment_summary_job(
                str(job["job_id"]),
                status="failed" if terminal else "queued",
                result=dict(result),
                last_error=_segment_summary_job_error(result),
                available_at=time.time() + _segment_summary_retry_delay(attempts) if not terminal else None,
            )
            if terminal:
                failed += 1
            else:
                requeued += 1
        if updated:
            processed.append(updated)
    return {
        "schema": "adaos.conversation.segment_summary_jobs.process.v1",
        "ok": True,
        "status": "processed" if processed else "idle",
        "processed_count": len(processed),
        "completed": completed,
        "failed": failed,
        "requeued": requeued,
        "jobs": processed,
    }


def list_segment_summary_jobs(
    *,
    conversation_id: str | None = None,
    thread_id: str | None = None,
    statuses: list[str] | tuple[str, ...] | set[str] | None = None,
    limit: int = 100,
    ascending: bool = False,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where: list[str] = []
    params: list[Any] = []
    cid = str(conversation_id or "").strip()
    if cid:
        where.append("conversation_id=?")
        params.append(cid)
    clean_thread = str(thread_id or "").strip()
    if clean_thread:
        where.append("thread_id=?")
        params.append(clean_thread)
    elif thread_id is not None:
        where.append("thread_id IS NULL")
    clean_statuses = [str(item or "").strip() for item in (statuses or []) if str(item or "").strip()]
    if clean_statuses:
        where.append(f"status IN ({','.join('?' for _ in clean_statuses)})")
        params.extend(clean_statuses)
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""
    order = "ASC" if ascending else "DESC"
    safe_limit = max(1, min(int(limit or 100), 1000))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_segment_summary_jobs
            {sql_where}
            ORDER BY updated_at {order}
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
    return [_row_to_segment_summary_job(row) for row in rows]


def segment_summary_job_health(
    *,
    conversation_id: str | None = None,
    thread_id: str | None = None,
) -> dict[str, Any]:
    if not ensure_schema():
        return {"schema": "adaos.conversation.segment_summary_jobs.health.v1", "status": "unavailable"}
    jobs = list_segment_summary_jobs(conversation_id=conversation_id, thread_id=thread_id, limit=500)
    counts: dict[str, int] = {}
    for job in jobs:
        status = str(job.get("status") or "unknown")
        counts[status] = counts.get(status, 0) + 1
    latest_error = next((job.get("last_error") for job in jobs if job.get("last_error")), None)
    pending = counts.get("queued", 0) + counts.get("running", 0)
    if counts.get("failed", 0):
        status = "failed"
    elif pending:
        status = "pending"
    else:
        status = "ok"
    return {
        "schema": "adaos.conversation.segment_summary_jobs.health.v1",
        "status": status,
        "conversation_id": str(conversation_id or "").strip() or None,
        "thread_id": str(thread_id or "").strip() or None,
        "counts": counts,
        "pending_count": pending,
        "latest_error": latest_error,
        "latest_job_id": str(jobs[0].get("job_id") or "") if jobs else None,
    }


def _mark_segment_summary_job_running(job_id: str, *, attempts: int) -> None:
    now = time.time()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.execute(
            """
            UPDATE conversation_segment_summary_jobs
            SET status='running', attempts=?, updated_at=?, last_error=NULL
            WHERE job_id=?
            """,
            (attempts, now, job_id),
        )
        con.commit()


def _finish_segment_summary_job(
    job_id: str,
    *,
    status: str,
    result: Mapping[str, Any],
    last_error: str | None = None,
    available_at: float | None = None,
) -> dict[str, Any] | None:
    now = time.time()
    fields = ["status=?", "result_json=?", "last_error=?", "updated_at=?"]
    params: list[Any] = [status, _json_dump(dict(result)), last_error, now]
    if available_at is not None:
        fields.append("available_at=?")
        params.append(float(available_at))
    if status in {"completed", "failed"}:
        fields.append("completed_at=?")
        params.append(now)
    params.append(job_id)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute(
            f"UPDATE conversation_segment_summary_jobs SET {', '.join(fields)} WHERE job_id=?",
            params,
        )
        row = con.execute("SELECT * FROM conversation_segment_summary_jobs WHERE job_id=?", (job_id,)).fetchone()
        con.commit()
    return _row_to_segment_summary_job(row) if row else None


def _segment_summary_retry_delay(attempts: int) -> float:
    return min(300.0, float(2 ** max(0, min(attempts, 8))))


def _segment_summary_job_error(result: Mapping[str, Any]) -> str:
    return str(result.get("error") or result.get("status") or "segment_summary_failed")[:500]


def _retrieval_health_counts(
    *,
    conversation_id: str | None = None,
    thread_id: str | None = None,
) -> dict[str, int]:
    where_messages = ["redaction_state!='redacted'"]
    where_segments = ["redaction_state!='redacted'"]
    message_params: list[Any] = []
    segment_params: list[Any] = []
    if conversation_id:
        where_messages.append("conversation_id=?")
        where_segments.append("conversation_id=?")
        message_params.append(conversation_id)
        segment_params.append(conversation_id)
    if thread_id:
        where_messages.append("thread_id=?")
        where_segments.append("thread_id=?")
        message_params.append(thread_id)
        segment_params.append(thread_id)
    with _sql().connect() as con:  # type: ignore[union-attr]
        message_count = int(
            con.execute(
                f"SELECT COUNT(*) FROM conversation_messages WHERE {' AND '.join(where_messages)}",
                message_params,
            ).fetchone()[0]
            or 0
        )
        segment_count = int(
            con.execute(
                f"SELECT COUNT(*) FROM conversation_segments WHERE {' AND '.join(where_segments)}",
                segment_params,
            ).fetchone()[0]
            or 0
        )
        memory_count = int(
            con.execute("SELECT COUNT(*) FROM conversation_memory_items WHERE redaction_state!='redacted'").fetchone()[0]
            or 0
        )
    return {"messages": message_count, "segments": segment_count, "memory": memory_count}


def _row_value(row: sqlite3.Row | dict[str, Any], key: str, default: Any = None) -> Any:
    if isinstance(row, sqlite3.Row):
        try:
            return row[key] if key in row.keys() else default
        except Exception:
            return default
    return row.get(key, default)


def _row_to_message(row: sqlite3.Row | tuple[Any, ...]) -> dict[str, Any]:
    if not isinstance(row, sqlite3.Row):
        keys = [
            "message_id",
            "conversation_id",
            "thread_id",
            "seq",
            "webspace_id",
            "channel_id",
            "owner",
            "actor_id",
            "actor_label",
            "actor_icon",
            "role",
            "text",
            "route_id",
            "ts",
            "request_id",
            "turn_trace_id",
            "payload_json",
            "meta_json",
        ]
        row = dict(zip(keys, row, strict=False))  # type: ignore[assignment]
    payload = _json_load(_row_value(row, "payload_json"), {})
    meta = _json_load(_row_value(row, "meta_json"), {})
    msg = dict(payload) if isinstance(payload, dict) else {}
    msg["id"] = str(_row_value(row, "message_id") or msg.get("id") or "")
    msg["from"] = str(msg.get("from") or _row_value(row, "role") or "")
    msg["text"] = str(_row_value(row, "text") or msg.get("text") or "")
    msg["ts"] = float(_row_value(row, "ts") or msg.get("ts") or 0.0)
    msg["seq"] = int(_row_value(row, "seq") or 0)
    msg["conversation_id"] = str(_row_value(row, "conversation_id") or "")
    msg["webspace_id"] = str(_row_value(row, "webspace_id") or "")
    if _row_value(row, "thread_id"):
        msg["thread_id"] = str(_row_value(row, "thread_id"))
    msg["dialog_channel_id"] = str(_row_value(row, "channel_id") or "")
    if _row_value(row, "actor_id"):
        msg.setdefault("active_agent_id", str(_row_value(row, "actor_id")))
    if _row_value(row, "actor_label"):
        msg.setdefault("active_agent_label", str(_row_value(row, "actor_label")))
    if _row_value(row, "actor_icon"):
        msg.setdefault("active_agent_icon", str(_row_value(row, "actor_icon")))
    # User turns are owned by the selected conversational agent through their
    # canonical metadata, while actor_id correctly remains empty (the actor is
    # the user).  Promote that routing identity into the compact projection so
    # browser-side agent filtering keeps both halves of the turn after the
    # optimistic echo is replaced by a durable snapshot.
    if isinstance(meta, dict):
        for field in (
            "active_agent_id",
            "active_agent_label",
            "active_agent_icon",
            "active_agent_avatar_ref",
            "active_agent_gender",
            "active_agent_voice",
        ):
            value = meta.get(field)
            if isinstance(value, str) and value.strip():
                msg.setdefault(field, value.strip())
    if _row_value(row, "turn_trace_id"):
        msg["turn_trace_id"] = str(_row_value(row, "turn_trace_id"))
    msg["retention_class"] = str(_row_value(row, "retention_class", "normal") or "normal")
    msg["retention_until"] = _row_value(row, "retention_until")
    msg["redaction_state"] = str(_row_value(row, "redaction_state", "active") or "active")
    msg["redacted_at"] = _row_value(row, "redacted_at")
    msg["redaction_reason"] = _row_value(row, "redaction_reason")
    if isinstance(meta, dict) and meta:
        msg["_meta"] = meta
    return msg


def _row_to_segment(row: sqlite3.Row) -> dict[str, Any]:
    refs = _json_load(row["source_refs_json"], [])
    return {
        "id": str(row["segment_id"] or ""),
        "segment_id": str(row["segment_id"] or ""),
        "conversation_id": str(row["conversation_id"] or ""),
        "thread_id": row["thread_id"],
        "start_seq": int(row["start_seq"] or 0),
        "end_seq": int(row["end_seq"] or 0),
        "message_count": int(row["message_count"] or 0),
        "summary": str(row["summary"] or ""),
        "source_refs": refs if isinstance(refs, list) else [],
        "retention_class": str(row["retention_class"] or "normal"),
        "redaction_state": str(row["redaction_state"] or "active"),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


def _row_to_segment_summary_job(row: sqlite3.Row) -> dict[str, Any]:
    result = _json_load(row["result_json"], {})
    return {
        "schema": "adaos.conversation.segment_summary_job.v1",
        "id": str(row["job_id"] or ""),
        "job_id": str(row["job_id"] or ""),
        "conversation_id": str(row["conversation_id"] or ""),
        "thread_id": row["thread_id"],
        "status": str(row["status"] or "queued"),
        "segment_size": int(row["segment_size"] or 40),
        "priority": int(row["priority"] or 100),
        "attempts": int(row["attempts"] or 0),
        "max_attempts": int(row["max_attempts"] or 3),
        "available_at": float(row["available_at"] or 0.0),
        "last_error": row["last_error"],
        "result": result if isinstance(result, dict) else {},
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
        "completed_at": row["completed_at"],
    }


def _row_to_conversation(row: sqlite3.Row) -> dict[str, Any]:
    initiator = _json_load(row["initiator_json"], {})
    policy = _json_load(row["policy_json"], {})
    meta = _json_load(row["meta_json"], {})
    return {
        "conversation_id": row["conversation_id"],
        "webspace_id": row["webspace_id"],
        "kind": row["kind"],
        "owner": row["owner"],
        "title": row["title"],
        "active_agent_id": row["active_agent_id"],
        "status": row["status"],
        "retention_class": _row_value(row, "retention_class", "normal"),
        "retention_until": _row_value(row, "retention_until"),
        "redaction_state": _row_value(row, "redaction_state", "active"),
        "redacted_at": _row_value(row, "redacted_at"),
        "redaction_reason": _row_value(row, "redaction_reason"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "initiator": initiator if isinstance(initiator, dict) else {},
        "policy": policy if isinstance(policy, dict) else {},
        "meta": meta if isinstance(meta, dict) else {},
    }


def _row_to_agent(row: sqlite3.Row) -> dict[str, Any]:
    aliases = _json_load(row["aliases_json"], [])
    voice_profile = _json_load(row["voice_profile_json"], {})
    meta = _json_load(row["meta_json"], {})
    policy = _json_load(row["policy_json"], {})
    record = {
        "id": str(row["agent_id"] or ""),
        "label": str(row["label"] or ""),
        "owner": str(row["owner"] or ""),
        "channel_id": str(row["channel_id"] or ""),
        "skill": str(row["skill_id"] or ""),
        "kind": str(row["kind"] or "agent"),
        "character_id": str(row["character_id"] or ""),
        "aliases": [str(item) for item in aliases if str(item or "").strip()] if isinstance(aliases, list) else [],
        "gender": str(row["gender"] or ""),
        "voice": str(row["voice"] or ""),
        "icon": str(row["icon"] or ""),
        "voice_profile": voice_profile if isinstance(voice_profile, dict) else {},
        "source": str(row["source"] or ""),
        "policy": policy if isinstance(policy, dict) else {},
    }
    if isinstance(meta, dict):
        record.update({k: v for k, v in meta.items() if k not in record})
    return record


def upsert_conversation(
    *,
    conversation_id: str,
    webspace_id: str,
    owner: str,
    kind: str = "conversation",
    title: str | None = None,
    active_agent_id: str | None = None,
    status: str = "active",
    initiator: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    ts: float | None = None,
) -> bool:
    if not ensure_schema():
        return False
    now = float(ts or time.time())
    initiator_json = _json_dump(dict(initiator or {}))
    policy_json = _json_dump(dict(policy or {}))
    meta_json = _json_dump(dict(meta or {}))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        current = con.execute(
            """
            SELECT webspace_id, kind, owner, title, active_agent_id, status,
                   initiator_json, policy_json, meta_json
            FROM conversation_conversations
            WHERE conversation_id=?
            """,
            (conversation_id,),
        ).fetchone()
        if current is not None:
            effective_title = title if title is not None else current["title"]
            effective_agent = (
                active_agent_id
                if active_agent_id is not None
                else current["active_agent_id"]
            )
            effective_policy = (str(current["policy_json"] or "{}")
                if policy is None and current["owner"] == owner and current["webspace_id"] == webspace_id
                else policy_json)
            unchanged = (
                str(current["webspace_id"] or "") == str(webspace_id or "")
                and str(current["kind"] or "") == str(kind or "")
                and str(current["owner"] or "") == str(owner or "")
                and current["title"] == effective_title
                and current["active_agent_id"] == effective_agent
                and str(current["status"] or "") == str(status or "")
                and str(current["initiator_json"] or "") == initiator_json
                and str(current["policy_json"] or "") == effective_policy
                and str(current["meta_json"] or "") == meta_json
            )
            if unchanged:
                return True
        con.execute(
            """
            INSERT INTO conversation_conversations(
                conversation_id, webspace_id, kind, owner, title, active_agent_id,
                status, created_at, updated_at, initiator_json, policy_json, meta_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                webspace_id=excluded.webspace_id,
                kind=excluded.kind,
                owner=excluded.owner,
                title=COALESCE(excluded.title, conversation_conversations.title),
                active_agent_id=COALESCE(excluded.active_agent_id, conversation_conversations.active_agent_id),
                status=excluded.status,
                updated_at=excluded.updated_at,
                initiator_json=excluded.initiator_json,
                policy_json=CASE WHEN ?=1
                    AND conversation_conversations.owner=excluded.owner
                    AND conversation_conversations.webspace_id=excluded.webspace_id
                    THEN conversation_conversations.policy_json ELSE excluded.policy_json END,
                meta_json=excluded.meta_json
            """,
            (
                conversation_id,
                webspace_id,
                kind,
                owner,
                title,
                active_agent_id,
                status,
                now,
                now,
                initiator_json,
                policy_json,
                meta_json,
                int(policy is None),
            ),
        )
        con.commit()
    return True


def get_conversation(conversation_id: str, *, include_redacted: bool = False) -> dict[str, Any] | None:
    cid = str(conversation_id or "").strip()
    if not cid or not ensure_schema():
        return None
    where = ["conversation_id=?"]
    params: list[Any] = [cid]
    if not include_redacted:
        where.append("redaction_state!='redacted'")
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            f"SELECT * FROM conversation_conversations WHERE {' AND '.join(where)}",
            params,
        ).fetchone()
    return _row_to_conversation(row) if row else None


def merge_conversations(
    *, source_conversation_id: str, target_conversation_id: str, expected_owner: str | None = None
) -> dict[str, Any]:
    source_id = str(source_conversation_id or "").strip()
    target_id = str(target_conversation_id or "").strip()
    if not source_id or not target_id:
        raise ValueError("source_conversation_id and target_conversation_id are required")
    if source_id == target_id or not ensure_schema():
        return {"ok": True, "source": source_id, "target": target_id, "messages_moved": 0}
    moved = 0
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        target = con.execute(
            "SELECT owner FROM conversation_conversations WHERE conversation_id=?",
            (target_id,),
        ).fetchone()
        source = con.execute(
            "SELECT * FROM conversation_conversations WHERE conversation_id=?",
            (source_id,),
        ).fetchone()
        if not source:
            return {"ok": True, "source": source_id, "target": target_id, "messages_moved": 0}
        if not target:
            raise ValueError(f"target conversation does not exist: {target_id}")
        if expected_owner is not None and (source["owner"] != expected_owner or target["owner"] != expected_owner):
            return {"ok": False, "source": source_id, "target": target_id, "messages_moved": 0}
        try:
            next_seq = int(
                con.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM conversation_messages WHERE conversation_id=?",
                    (target_id,),
                ).fetchone()[0]
                or 0
            )
            sequence_offset = next_seq
            rows = con.execute(
                "SELECT * FROM conversation_messages WHERE conversation_id=? ORDER BY ts ASC, seq ASC",
                (source_id,),
            ).fetchall()
            for row in rows:
                next_seq += 1
                try:
                    con.execute(
                        "UPDATE conversation_messages SET conversation_id=?, seq=? WHERE message_id=?",
                        (target_id, next_seq, row["message_id"]),
                    )
                except sqlite3.IntegrityError:
                    con.execute(
                        "UPDATE conversation_messages SET conversation_id=?, seq=?, idempotency_key=NULL WHERE message_id=?",
                        (target_id, next_seq, row["message_id"]),
                    )
                _message_fts_upsert(
                    con,
                    message_id=str(row["message_id"]),
                    conversation_id=target_id,
                    thread_id=str(row["thread_id"] or "").strip() or None,
                    webspace_id=str(row["webspace_id"] or ""),
                    channel_id=str(row["channel_id"] or ""),
                    owner=str(row["owner"] or ""),
                    role=str(row["role"] or ""),
                    text=str(row["text"] or ""),
                )
                moved += 1
            con.execute("UPDATE conversation_threads SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute("UPDATE conversation_turn_traces SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute("UPDATE conversation_dialog_channels SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute("UPDATE conversation_active_dialog_channels SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute("UPDATE conversation_dialog_frames SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute(
                "UPDATE conversation_segments SET conversation_id=?, start_seq=start_seq+?, end_seq=end_seq+? WHERE conversation_id=?",
                (target_id, sequence_offset, sequence_offset, source_id),
            )
            con.execute("UPDATE conversation_segment_summary_jobs SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute("UPDATE conversation_audit_events SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute("UPDATE conversation_development_changes SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            con.execute("UPDATE conversation_development_runs SET conversation_id=? WHERE conversation_id=?", (target_id, source_id))
            source_meta = _json_load(source["meta_json"], {})
            source_meta = dict(source_meta) if isinstance(source_meta, Mapping) else {}
            source_meta.update({"merged_into": target_id, "merged_at": time.time()})
            con.execute(
                "UPDATE conversation_conversations SET status='merged', updated_at=?, meta_json=? WHERE conversation_id=?",
                (time.time(), _json_dump(source_meta), source_id),
            )
            con.commit()
        except Exception:
            con.rollback()
            raise
    return {"ok": True, "source": source_id, "target": target_id, "messages_moved": moved}


def merge_conversations_by_prefix(
    *, prefix: str, target_conversation_id: str, expected_owner: str | None = None
) -> dict[str, Any]:
    token = str(prefix or "").strip()
    target_id = str(target_conversation_id or "").strip()
    if not token or not target_id or not ensure_schema():
        return {"ok": True, "target": target_id, "sources": [], "messages_moved": 0}
    with _sql().connect() as con:  # type: ignore[union-attr]
        query = """
            SELECT c.conversation_id FROM conversation_conversations AS c
            WHERE instr(c.conversation_id, ?) = 1 AND c.conversation_id!=?
            AND (c.status!='merged' OR EXISTS (
                SELECT 1 FROM conversation_messages AS m WHERE m.conversation_id=c.conversation_id
            ))
        """
        params = [token, target_id]
        if expected_owner is not None:
            query += " AND owner=?"
            params.append(expected_owner)
        rows = con.execute(query, params).fetchall()
    results = [
        merge_conversations(
            source_conversation_id=str(row[0]), target_conversation_id=target_id, expected_owner=expected_owner
        )
        for row in rows
    ]
    return {
        "ok": True,
        "target": target_id,
        "sources": [item["source"] for item in results],
        "messages_moved": sum(int(item.get("messages_moved") or 0) for item in results),
    }


def start_thread(
    *,
    conversation_id: str,
    thread_id: str | None = None,
    title: str | None = None,
    created_by: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    status: str = "active",
    ts: float | None = None,
) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id is required")
    tid = _normalize_id(thread_id, "thread")
    now = float(ts or time.time())
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute(
            """
            INSERT INTO conversation_threads(
                thread_id, conversation_id, title, status, created_at,
                updated_at, created_by_json, meta_json
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(thread_id) DO UPDATE SET
                conversation_id=excluded.conversation_id,
                title=COALESCE(excluded.title, conversation_threads.title),
                status=excluded.status,
                updated_at=excluded.updated_at,
                created_by_json=excluded.created_by_json,
                meta_json=excluded.meta_json
            """,
            (
                tid,
                cid,
                str(title or "").strip() or None,
                str(status or "active").strip() or "active",
                now,
                now,
                _json_dump(dict(created_by or {})),
                _json_dump(dict(meta or {})),
            ),
        )
        con.commit()
        row = con.execute(
            "SELECT * FROM conversation_threads WHERE thread_id=?",
            (tid,),
        ).fetchone()
    if not row:
        return None
    return _row_to_thread(row)


def start_threads_batch(threads: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Upsert conversation threads in one transaction for migration/import paths."""
    if not threads or not ensure_schema():
        return []
    thread_ids: list[str] = []
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")
            for raw in threads:
                item = dict(raw)
                conversation_id = str(item.get("conversation_id") or "").strip()
                if not conversation_id:
                    raise ValueError("conversation_id is required")
                thread_id = _normalize_id(item.get("thread_id"), "thread")
                now = float(item.get("ts") or time.time())
                con.execute(
                    """
                    INSERT INTO conversation_threads(
                        thread_id, conversation_id, title, status, created_at,
                        updated_at, created_by_json, meta_json
                    ) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        conversation_id=excluded.conversation_id,
                        title=COALESCE(excluded.title, conversation_threads.title),
                        status=excluded.status,
                        updated_at=excluded.updated_at,
                        created_by_json=excluded.created_by_json,
                        meta_json=excluded.meta_json
                    """,
                    (
                        thread_id,
                        conversation_id,
                        str(item.get("title") or "").strip() or None,
                        str(item.get("status") or "active").strip() or "active",
                        now,
                        now,
                        _json_dump(dict(item.get("created_by") or {})),
                        _json_dump(dict(item.get("meta") or {})),
                    ),
                )
                thread_ids.append(thread_id)
            con.commit()
        except Exception:
            con.rollback()
            raise
        rows = [
            con.execute("SELECT * FROM conversation_threads WHERE thread_id=?", (thread_id,)).fetchone()
            for thread_id in thread_ids
        ]
    return [_row_to_thread(row) for row in rows if row is not None]


def _row_to_thread(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "thread_id": row["thread_id"],
        "id": row["thread_id"],
        "conversation_id": row["conversation_id"],
        "title": row["title"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "created_by": _json_load(row["created_by_json"], {}),
        "meta": _json_load(row["meta_json"], {}),
    }


def _row_to_development_change(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "schema": "adaos.conversation.development_change.v1",
        "change_id": row["change_id"],
        "conversation_id": row["conversation_id"],
        "thread_id": row["thread_id"],
        "topic_id": row["topic_id"],
        "status": row["status"],
        "source_message_ids": _json_load(row["source_message_ids_json"], []),
        "source_refs": _json_load(row["source_refs_json"], {}),
        "artifact_refs": _json_load(row["artifact_refs_json"], []),
        "revision_refs": _json_load(row["revision_refs_json"], []),
        "commit_refs": _json_load(row["commit_refs_json"], []),
        "result_message_id": row["result_message_id"],
        "request_id": row["request_id"],
        "model": row["model"],
        "summary": row["summary"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "meta": _json_load(row["meta_json"], {}),
    }


def upsert_development_change(
    *,
    change_id: str,
    conversation_id: str,
    thread_id: str | None = None,
    topic_id: str | None = None,
    status: str = "accepted",
    source_message_ids: Sequence[str] | None = None,
    source_refs: Mapping[str, Any] | None = None,
    artifact_refs: Sequence[Mapping[str, Any]] | None = None,
    revision_refs: Sequence[Mapping[str, Any] | str] | None = None,
    commit_refs: Sequence[Mapping[str, Any] | str] | None = None,
    result_message_id: str | None = None,
    request_id: str | None = None,
    model: str | None = None,
    summary: str | None = None,
    meta: Mapping[str, Any] | None = None,
    ts: float | None = None,
) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    cid = str(change_id or "").strip()
    conversation = str(conversation_id or "").strip()
    if not cid or not conversation:
        raise ValueError("change_id and conversation_id are required")
    now = float(ts or time.time())
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        existing = con.execute(
            "SELECT * FROM conversation_development_changes WHERE change_id=?",
            (cid,),
        ).fetchone()
        existing_change = _row_to_development_change(existing) if existing else {}

        def _selected_sequence(key: str, incoming: Sequence[Any] | None) -> list[Any]:
            if incoming is not None:
                return list(incoming)
            value = existing_change.get(key)
            return list(value) if isinstance(value, list) else []

        selected_source_ids = [str(item) for item in _selected_sequence("source_message_ids", source_message_ids) if str(item).strip()]
        selected_artifacts = [dict(item) for item in _selected_sequence("artifact_refs", artifact_refs) if isinstance(item, Mapping)]
        selected_revisions = _selected_sequence("revision_refs", revision_refs)
        selected_commits = _selected_sequence("commit_refs", commit_refs)
        selected_source_refs = dict(source_refs) if source_refs is not None else dict(existing_change.get("source_refs") or {})
        selected_meta = dict(existing_change.get("meta") or {})
        if meta is not None:
            selected_meta.update(dict(meta))
        con.execute(
            """
            INSERT INTO conversation_development_changes(
                change_id, conversation_id, thread_id, topic_id, status,
                source_message_ids_json, source_refs_json, artifact_refs_json,
                revision_refs_json, commit_refs_json, result_message_id,
                request_id, model, summary, created_at, updated_at, meta_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(change_id) DO UPDATE SET
                conversation_id=excluded.conversation_id,
                thread_id=COALESCE(excluded.thread_id, conversation_development_changes.thread_id),
                topic_id=COALESCE(excluded.topic_id, conversation_development_changes.topic_id),
                status=excluded.status,
                source_message_ids_json=excluded.source_message_ids_json,
                source_refs_json=excluded.source_refs_json,
                artifact_refs_json=excluded.artifact_refs_json,
                revision_refs_json=excluded.revision_refs_json,
                commit_refs_json=excluded.commit_refs_json,
                result_message_id=COALESCE(excluded.result_message_id, conversation_development_changes.result_message_id),
                request_id=COALESCE(excluded.request_id, conversation_development_changes.request_id),
                model=COALESCE(excluded.model, conversation_development_changes.model),
                summary=COALESCE(excluded.summary, conversation_development_changes.summary),
                updated_at=excluded.updated_at,
                meta_json=excluded.meta_json
            """,
            (
                cid,
                conversation,
                str(thread_id or existing_change.get("thread_id") or "").strip() or None,
                str(topic_id or existing_change.get("topic_id") or "").strip() or None,
                str(status or existing_change.get("status") or "accepted").strip() or "accepted",
                _json_dump(selected_source_ids),
                _json_dump(selected_source_refs),
                _json_dump(selected_artifacts),
                _json_dump(selected_revisions),
                _json_dump(selected_commits),
                str(result_message_id or "").strip() or None,
                str(request_id or "").strip() or None,
                str(model or "").strip() or None,
                str(summary or "").strip() or None,
                float(existing_change.get("created_at") or now),
                now,
                _json_dump(selected_meta),
            ),
        )
        con.commit()
        row = con.execute(
            "SELECT * FROM conversation_development_changes WHERE change_id=?",
            (cid,),
        ).fetchone()
    return _row_to_development_change(row) if row else None


def get_development_change(change_id: str) -> dict[str, Any] | None:
    token = str(change_id or "").strip()
    if not token or not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM conversation_development_changes WHERE change_id=?",
            (token,),
        ).fetchone()
    return _row_to_development_change(row) if row else None


def list_development_changes(
    *,
    conversation_id: str | None = None,
    topic_id: str | None = None,
    artifact_kind: str | None = None,
    artifact_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where: list[str] = []
    params: list[Any] = []
    if str(conversation_id or "").strip():
        where.append("conversation_id=?")
        params.append(str(conversation_id).strip())
    if str(topic_id or "").strip():
        where.append("topic_id=?")
        params.append(str(topic_id).strip())
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""
    safe_limit = max(1, min(int(limit or 100), 1000))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"SELECT * FROM conversation_development_changes {sql_where} ORDER BY updated_at DESC LIMIT ?",
            [*params, safe_limit],
        ).fetchall()
    changes = [_row_to_development_change(row) for row in rows]
    kind = str(artifact_kind or "").strip().lower().rstrip("s")
    artifact = str(artifact_id or "").strip()
    if kind or artifact:
        changes = [
            item
            for item in changes
            if any(
                (not kind or str(ref.get("kind") or "").strip().lower().rstrip("s") == kind)
                and (not artifact or str(ref.get("id") or ref.get("name") or "").strip() == artifact)
                for ref in item.get("artifact_refs") or []
                if isinstance(ref, Mapping)
            )
        ]
    return changes


_DEVELOPMENT_RUN_STATES = {
    "queued",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "superseded",
}


def _row_to_development_run(row: sqlite3.Row) -> dict[str, Any]:
    """Project the durable record through the strict Builder Run ABI."""

    return {
        "schema": "adaos.builder.run.v1",
        "run_id": row["run_id"],
        "change_id": row["change_id"],
        "activity": row["activity"],
        "executor": row["executor"],
        "purpose": row["purpose"],
        "adoption_status": row["adoption_status"],
        "status": row["status"],
        "context_packet_digest": row["context_packet_digest"],
        "environment_ref": row["environment_ref"],
        "input_refs": _json_load(row["input_refs_json"], []),
        "output_refs": _json_load(row["output_refs_json"], []),
        "evidence_refs": _json_load(row["evidence_refs_json"], []),
        "started_at": row["started_at"],
        "completed_at": row["completed_at"],
        "error": row["error"],
    }


def upsert_development_run(
    *,
    run_id: str,
    change_id: str,
    conversation_id: str,
    activity: str,
    executor: str,
    purpose: str | None = None,
    adoption_status: str | None = None,
    status: str = "queued",
    thread_id: str | None = None,
    topic_id: str | None = None,
    context_packet_digest: str | None = None,
    environment_ref: str | None = None,
    input_refs: Sequence[str] | None = None,
    output_refs: Sequence[str] | None = None,
    evidence_refs: Sequence[str] | None = None,
    started_at: str | None = None,
    completed_at: str | None = None,
    error: str | None = None,
    ts: float | None = None,
) -> dict[str, Any] | None:
    """Create or advance one execution Run linked to a stable product Change.

    A repeated ``run_id`` updates the same Run. It can never be rebound to a
    different Change or conversation, which prevents a retry/reconnect from
    manufacturing a second product-level Change.
    """

    if not ensure_schema():
        return None
    rid = str(run_id or "").strip()
    cid = str(change_id or "").strip()
    conversation = str(conversation_id or "").strip()
    selected_activity = str(activity or "").strip()
    selected_executor = str(executor or "").strip()
    requested_purpose = str(purpose or "").strip().lower() or None
    requested_adoption = str(adoption_status or "").strip().lower() or None
    selected_status = str(status or "queued").strip().lower()
    if not rid or not cid or not conversation or not selected_activity or not selected_executor:
        raise ValueError("run_id, change_id, conversation_id, activity, and executor are required")
    if selected_status not in _DEVELOPMENT_RUN_STATES:
        raise ValueError(f"invalid Builder Run status: {selected_status}")
    if requested_purpose and requested_purpose not in {"iteration", "experiment", "evaluation", "recovery"}:
        raise ValueError(f"invalid Builder Run purpose: {requested_purpose}")
    if requested_adoption and requested_adoption not in {"not_applicable", "pending", "adopted", "discarded"}:
        raise ValueError(f"invalid Builder Run adoption status: {requested_adoption}")
    digest = str(context_packet_digest or "").strip() or None
    if digest and (
        not digest.startswith("sha256:")
        or len(digest) != 71
        or any(char not in "0123456789abcdef" for char in digest[7:])
    ):
        raise ValueError("context_packet_digest must use sha256:<64 hex> format")
    now = float(ts or time.time())
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        parent = con.execute(
            "SELECT conversation_id FROM conversation_development_changes WHERE change_id=?",
            (cid,),
        ).fetchone()
        if parent is None:
            raise ValueError("Builder Run requires an existing canonical Change")
        if str(parent["conversation_id"]) != conversation:
            raise ValueError("Builder Run conversation does not match its canonical Change")
        existing = con.execute(
            "SELECT * FROM conversation_development_runs WHERE run_id=?",
            (rid,),
        ).fetchone()
        if existing is not None:
            if str(existing["change_id"]) != cid:
                raise ValueError("run_id is already linked to a different Change")
            if str(existing["conversation_id"]) != conversation:
                raise ValueError("run_id is already linked to a different conversation")
            prior_status = str(existing["status"] or "queued").strip().lower()
            if prior_status in {"succeeded", "failed", "cancelled", "superseded"} and selected_status != prior_status:
                raise ValueError("a terminal Builder Run cannot transition to a different status")
        selected_purpose = requested_purpose or (str(existing["purpose"]) if existing is not None else "iteration")
        selected_adoption = requested_adoption or (
            str(existing["adoption_status"]) if existing is not None else "not_applicable"
        )

        def _refs(column: str, incoming: Sequence[str] | None) -> list[str]:
            if incoming is None and existing is not None:
                return [
                    str(item).strip()
                    for item in _json_load(existing[column], [])
                    if str(item).strip()
                ][-100:]
            return list(dict.fromkeys(str(item).strip() for item in incoming or [] if str(item).strip()))[-100:]

        con.execute(
            """
            INSERT INTO conversation_development_runs(
                run_id, change_id, conversation_id, thread_id, topic_id,
                activity, executor, purpose, adoption_status, status, context_packet_digest,
                environment_ref, input_refs_json, output_refs_json,
                evidence_refs_json, started_at, completed_at, error,
                created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(run_id) DO UPDATE SET
                thread_id=COALESCE(excluded.thread_id, conversation_development_runs.thread_id),
                topic_id=COALESCE(excluded.topic_id, conversation_development_runs.topic_id),
                activity=excluded.activity,
                executor=excluded.executor,
                purpose=excluded.purpose,
                adoption_status=excluded.adoption_status,
                status=excluded.status,
                context_packet_digest=COALESCE(excluded.context_packet_digest, conversation_development_runs.context_packet_digest),
                environment_ref=COALESCE(excluded.environment_ref, conversation_development_runs.environment_ref),
                input_refs_json=excluded.input_refs_json,
                output_refs_json=excluded.output_refs_json,
                evidence_refs_json=excluded.evidence_refs_json,
                started_at=COALESCE(conversation_development_runs.started_at, excluded.started_at),
                completed_at=COALESCE(excluded.completed_at, conversation_development_runs.completed_at),
                error=COALESCE(excluded.error, conversation_development_runs.error),
                updated_at=excluded.updated_at
            """,
            (
                rid,
                cid,
                conversation,
                str(thread_id or "").strip() or None,
                str(topic_id or "").strip() or None,
                selected_activity,
                selected_executor,
                selected_purpose,
                selected_adoption,
                selected_status,
                digest,
                str(environment_ref or "").strip() or None,
                _json_dump(_refs("input_refs_json", input_refs)),
                _json_dump(_refs("output_refs_json", output_refs)),
                _json_dump(_refs("evidence_refs_json", evidence_refs)),
                str(started_at or "").strip() or None,
                str(completed_at or "").strip() or None,
                str(error or "").strip() or None,
                float(existing["created_at"]) if existing is not None else now,
                now,
            ),
        )
        con.commit()
        row = con.execute(
            "SELECT * FROM conversation_development_runs WHERE run_id=?",
            (rid,),
        ).fetchone()
    return _row_to_development_run(row) if row else None


def get_development_run(run_id: str) -> dict[str, Any] | None:
    token = str(run_id or "").strip()
    if not token or not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM conversation_development_runs WHERE run_id=?",
            (token,),
        ).fetchone()
    return _row_to_development_run(row) if row else None


def list_development_runs(
    *,
    change_id: str | None = None,
    conversation_id: str | None = None,
    topic_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("change_id", change_id),
        ("conversation_id", conversation_id),
        ("topic_id", topic_id),
    ):
        token = str(value or "").strip()
        if token:
            where.append(f"{column}=?")
            params.append(token)
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""
    safe_limit = max(1, min(int(limit or 100), 1000))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"SELECT * FROM conversation_development_runs {sql_where} ORDER BY updated_at DESC LIMIT ?",
            [*params, safe_limit],
        ).fetchall()
    return [_row_to_development_run(row) for row in rows]


def save_channel_capability_profile(record: Mapping[str, Any]) -> dict[str, Any] | None:
    value = dict(record or {})
    profile_id = str(value.get("profile_id") or "").strip()
    if not profile_id:
        raise ValueError("profile_id is required")
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.execute(
            """
            INSERT INTO conversation_channel_capability_profiles(
                profile_id, version, transport, client, surface, payload_json,
                fresh_until, updated_at
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(profile_id) DO UPDATE SET
                version=excluded.version,
                transport=excluded.transport,
                client=excluded.client,
                surface=excluded.surface,
                payload_json=excluded.payload_json,
                fresh_until=excluded.fresh_until,
                updated_at=excluded.updated_at
            WHERE excluded.version >= conversation_channel_capability_profiles.version
            """,
            (
                profile_id,
                int(value.get("version") or 1),
                str(value.get("transport") or ""),
                str(value.get("client") or ""),
                str(value.get("surface") or ""),
                _json_dump(value),
                value.get("fresh_until"),
                str(value.get("updated_at") or ""),
            ),
        )
        con.commit()
    return get_channel_capability_profile(profile_id)


def get_channel_capability_profile(profile_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT payload_json FROM conversation_channel_capability_profiles WHERE profile_id=?",
            (str(profile_id or "").strip(),),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


def save_interaction(
    record: Mapping[str, Any],
    *,
    expected_generation: int | None = None,
    create_only: bool = False,
    content_retention_until: float | None = None,
    audit_retention_until: float | None = None,
) -> dict[str, Any] | None:
    value = dict(record or {})
    interaction_id = str(value.get("interaction_id") or "").strip()
    if not interaction_id:
        raise ValueError("interaction_id is required")
    if (
        content_retention_until is not None
        and audit_retention_until is not None
        and float(content_retention_until) > float(audit_retention_until)
    ):
        raise ValueError("content retention cannot outlive audit retention")
    if not ensure_schema():
        return None
    created = False
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT generation, payload_json FROM conversation_interactions WHERE interaction_id=?",
            (interaction_id,),
        ).fetchone()
        if existing and create_only:
            con.rollback()
            return _json_load(existing["payload_json"], {})
        created = existing is None
        if expected_generation is not None:
            actual = int(existing["generation"]) if existing else -1
            if actual != int(expected_generation):
                con.rollback()
                raise ValueError(
                    f"stale interaction generation: expected {expected_generation}, current {actual}"
                )
        con.execute(
            """
            INSERT INTO conversation_interactions(
                interaction_id, conversation_id, thread_id, owner, status,
                generation, task_ref_json, workflow_ref_json,
                reply_route_ref_json, expires_at, payload_json, created_at,
                updated_at, completed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(interaction_id) DO UPDATE SET
                conversation_id=excluded.conversation_id,
                thread_id=excluded.thread_id,
                owner=excluded.owner,
                status=excluded.status,
                generation=excluded.generation,
                task_ref_json=excluded.task_ref_json,
                workflow_ref_json=excluded.workflow_ref_json,
                reply_route_ref_json=excluded.reply_route_ref_json,
                expires_at=excluded.expires_at,
                payload_json=excluded.payload_json,
                updated_at=excluded.updated_at,
                completed_at=excluded.completed_at
            """,
            (
                interaction_id,
                str(value.get("conversation_id") or ""),
                value.get("thread_id"),
                str(value.get("owner") or ""),
                str(value.get("status") or ""),
                int(value.get("generation") or 0),
                _json_dump(value.get("task_ref")) if value.get("task_ref") is not None else None,
                _json_dump(value.get("workflow_ref")) if value.get("workflow_ref") is not None else None,
                _json_dump(value.get("reply_route_ref")) if value.get("reply_route_ref") is not None else None,
                value.get("expires_at"),
                _json_dump(value),
                str(value.get("created_at") or ""),
                str(value.get("updated_at") or ""),
                value.get("completed_at"),
            ),
        )
        if content_retention_until is not None or audit_retention_until is not None:
            con.execute(
                """
                INSERT INTO conversation_interaction_retention(
                    interaction_id, content_retention_until, audit_retention_until,
                    content_state, redaction_receipt_id, updated_at
                ) VALUES(?,?,?,'active',NULL,?)
                ON CONFLICT(interaction_id) DO UPDATE SET
                    content_retention_until=excluded.content_retention_until,
                    audit_retention_until=excluded.audit_retention_until,
                    updated_at=excluded.updated_at
                """,
                (
                    interaction_id,
                    float(content_retention_until) if content_retention_until is not None else None,
                    float(audit_retention_until) if audit_retention_until is not None else None,
                    time.time(),
                ),
            )
        con.commit()
    stored = get_interaction(interaction_id)
    _publish_interaction_projection_invalidation(
        "conversation.interaction.created" if created else "conversation.interaction.changed"
    )
    return stored


def commit_interaction_supersession(
    interaction: Mapping[str, Any],
    replacement: Mapping[str, Any],
    *,
    expected_generation: int,
    expected_current: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Atomically supersede one decision and create its semantic replacement."""

    current = dict(interaction or {})
    candidate = dict(replacement or {})
    current_id = str(current.get("interaction_id") or "").strip()
    candidate_id = str(candidate.get("interaction_id") or "").strip()
    if not current_id or not candidate_id or current_id == candidate_id:
        raise ValueError("distinct interaction and replacement ids are required")
    if not ensure_schema():
        raise ValueError("durable conversation store is unavailable")

    def _params(value: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            str(value.get("interaction_id") or ""),
            str(value.get("conversation_id") or ""),
            value.get("thread_id"),
            str(value.get("owner") or ""),
            str(value.get("status") or ""),
            int(value.get("generation") or 0),
            _json_dump(value.get("task_ref")) if value.get("task_ref") is not None else None,
            _json_dump(value.get("workflow_ref")) if value.get("workflow_ref") is not None else None,
            _json_dump(value.get("reply_route_ref")) if value.get("reply_route_ref") is not None else None,
            value.get("expires_at"),
            _json_dump(value),
            str(value.get("created_at") or ""),
            str(value.get("updated_at") or ""),
            value.get("completed_at"),
        )

    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT generation, payload_json FROM conversation_interactions WHERE interaction_id=?",
            (current_id,),
        ).fetchone()
        if row is None:
            con.rollback()
            raise ValueError("interaction disappeared before supersession")
        actual = int(row["generation"])
        if actual != int(expected_generation):
            con.rollback()
            raise ValueError(
                f"stale interaction generation: expected {expected_generation}, current {actual}"
            )
        if _json_load(row["payload_json"], {}) != dict(expected_current):
            con.rollback()
            raise ValueError("interaction changed before semantic supersession")
        if con.execute(
            "SELECT 1 FROM conversation_interactions WHERE interaction_id=?",
            (candidate_id,),
        ).fetchone() is not None:
            con.rollback()
            raise ValueError("replacement interaction_id already exists")
        active_dispatches = con.execute(
            "SELECT payload_json FROM conversation_interaction_dispatches WHERE interaction_id=?",
            (current_id,),
        ).fetchall()
        for dispatch_row in active_dispatches:
            dispatch = _json_load(dispatch_row["payload_json"], {})
            if str(dispatch.get("status") or "") in {"dispatching", "dispatched", "succeeded"}:
                con.rollback()
                raise ValueError("interaction effect is already active and cannot be superseded")
        con.execute(
            """
            UPDATE conversation_interactions SET
                conversation_id=?, thread_id=?, owner=?, status=?, generation=?,
                task_ref_json=?, workflow_ref_json=?, reply_route_ref_json=?,
                expires_at=?, payload_json=?, created_at=?, updated_at=?, completed_at=?
            WHERE interaction_id=?
            """,
            (*_params(current)[1:], current_id),
        )
        con.execute(
            """
            INSERT INTO conversation_interactions(
                interaction_id, conversation_id, thread_id, owner, status,
                generation, task_ref_json, workflow_ref_json,
                reply_route_ref_json, expires_at, payload_json, created_at,
                updated_at, completed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            _params(candidate),
        )
        edit_due = False
        for dispatch_row in active_dispatches:
            dispatch = _json_load(dispatch_row["payload_json"], {})
            if str(dispatch.get("status") or "") != "pending":
                continue
            dispatch["status"] = "rejected"
            dispatch["outcome"] = {"reason_code": "interaction_superseded"}
            dispatch["updated_at"] = str(current.get("updated_at") or "")
            con.execute(
                """
                UPDATE conversation_interaction_dispatches
                SET status='rejected', payload_json=?, updated_at=? WHERE dispatch_id=?
                """,
                (_json_dump(dispatch), dispatch["updated_at"], dispatch["dispatch_id"]),
            )
            edit_due |= interaction_updates.observe_outcome(con, dispatch["response_id"], "rejected")
        con.commit()
    if edit_due:
        interaction_updates.wake()
    _publish_interaction_projection_invalidation("conversation.interaction.changed")
    return {"interaction": current, "replacement": candidate}


def read_interaction_dispatch_statuses(response_ids: Sequence[str]) -> dict[str, str]:
    """Read outcome states needed to classify PA pages before hydration."""
    identifiers = list(dict.fromkeys(str(value).strip() for value in response_ids if str(value).strip()))
    if not identifiers or not ensure_schema():
        return {}
    result: dict[str, str] = {}
    with _sql().connect() as con:
        for offset in range(0, len(identifiers), 200):
            batch = identifiers[offset:offset + 200]
            placeholders = ",".join("?" for _ in batch)
            for response_id, status in con.execute(
                f"SELECT response_id, status FROM conversation_interaction_dispatches WHERE response_id IN ({placeholders})", batch
            ).fetchall():
                result[str(response_id)] = str(status)
    return result


def read_interaction_projection_inputs(interaction_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Read at most 100 projection inputs in one consistent durable snapshot.

    Internal data access only: the projection still rechecks each interaction's
    ACL. No result caching, no cross-principal sharing or lifecycle writes.
    Four bounded SELECTs replace per-item connection/query fan-out.
    """
    ids = list(dict.fromkeys(str(item or "").strip() for item in interaction_ids if str(item or "").strip()))
    if len(ids) > 100:
        raise ValueError("projection input page exceeds 100 identities")
    if not ids or not ensure_schema():
        return {}
    with _sql().connect(read_only=True) as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")

        def payloads(table: str, key: str, identities: Sequence[str]) -> dict[str, dict[str, Any]]:
            if not identities:
                return {}
            placeholders = ",".join("?" for _ in identities)
            rows = con.execute(f"SELECT {key}, payload_json FROM {table} WHERE {key} IN ({placeholders})", tuple(identities)).fetchall()
            return {row[key]: _json_load(row["payload_json"], {}) for row in rows}

        interactions = payloads("conversation_interactions", "interaction_id", ids)
        response_ids = {identity: str((item.get("metadata") or {}).get("accepted_response_id")
            or (item.get("metadata") or {}).get("latest_response_id") or "").strip()
            for identity, item in interactions.items()}
        responses = payloads("conversation_interaction_responses", "response_id", list(dict.fromkeys(
            value for value in response_ids.values() if value)))
        presentations = {}
        if interactions:
            requested = [(identity, str((responses.get(response_ids[identity]) or {}).get("presentation_id") or "").strip())
                for identity in interactions]
            rows = con.execute(f"""
                WITH requested(interaction_id, preferred_id) AS (VALUES {','.join('(?,?)' for _ in requested)})
                SELECT requested.interaction_id, p.payload_json
                FROM requested
                LEFT JOIN conversation_interaction_presentations p ON p.presentation_id =
                    CASE WHEN requested.preferred_id != '' THEN requested.preferred_id ELSE (
                        SELECT presentation_id FROM conversation_interaction_presentations
                        WHERE interaction_id=requested.interaction_id ORDER BY created_at DESC LIMIT 1
                    ) END
                """, tuple(value for pair in requested for value in pair)).fetchall()
            presentations = {row["interaction_id"]: _json_load(row["payload_json"], {}) if row["payload_json"] else None for row in rows}
        dispatches = payloads("conversation_interaction_dispatches", "response_id", list(dict.fromkeys(
            value for value in response_ids.values() if value)))
        return {identity: {"interaction": item, "response": responses.get(response_ids[identity]),
            "presentation": presentations.get(identity), "dispatch": dispatches.get(response_ids[identity])}
            for identity, item in interactions.items()}


def get_interaction(interaction_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT payload_json FROM conversation_interactions WHERE interaction_id=?",
            (str(interaction_id or "").strip(),),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


_LEGACY_BUILDER_MENU_COMMANDS = frozenset({
    "builder.process.inspect", "builder.change.plan", "builder.change.extend", "builder.prototype.edit",
    "builder.preview.prototype", "builder.preview.active", "builder.preview.publication", "builder.preview.link",
    "builder.project.list", "builder.help",
})


def is_conversation_action_menu(interaction: Mapping[str, Any]) -> bool:
    """Recognize the explicit role and still-readable menus from older producers."""
    if not isinstance(interaction, Mapping):
        return False
    metadata = interaction.get("metadata") or {}
    if not isinstance(metadata, Mapping):
        return False
    role = metadata.get("interaction_role")
    if role is not None:
        return role == "action_menu"
    owner = interaction.get("owner")
    spec = interaction.get("input_spec")
    no_required_input = isinstance(spec, Mapping) and spec.get("required_fields") == []
    if not no_required_input or metadata.get("continuation") is not None:
        return False
    kind = metadata.get("pending_action_kind")
    if owner == "skill:conversational_workflow_lab_skill":
        return (metadata.get("workflow_type") == "conversational_lab.request"
                and not kind and not interaction.get("expires_at") and not interaction.get("task_ref"))
    if owner != "skill:builder_skill" or metadata.get("domain") != "builder" or kind not in (None, "", "builder.change"):
        return False
    if (isinstance(metadata.get("surface_commands"), Mapping)
            or metadata.get("interaction_kind") in ("project_selection", "builder_context_selection")):
        return True
    # Older Builder replies put optional shortcuts directly on the Interaction.
    # Their semantic commands identify the menu independently of its language.
    actions = interaction.get("actions") or ()
    return (spec.get("kind") == "choice" and not interaction.get("task_ref") and not interaction.get("workflow_ref")
            and not interaction.get("expires_at") and bool(actions)
            and all(isinstance(action, Mapping) and str(action.get("command")) in _LEGACY_BUILDER_MENU_COMMANDS
                    and not action.get("confirmation_required") for action in actions))


def list_interactions(
    *,
    conversation_id: str | None = None,
    statuses: Sequence[str] | None = None,
    due_before: str | None = None,
    limit: int = 100,
    projection_view: str | None = None,
    webspace_id: str | None = None,
    assigned_to: str | None = None,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if webspace_id is not None:
        # The reply surface is authoritative when explicit. Old requests fall
        # back to their recorded source, then their owning conversation.
        origin = """COALESCE(
            NULLIF(json_extract(payload_json, '$.metadata.reply_webspace_id'), ''),
            NULLIF(json_extract(payload_json, '$.metadata.webspace_id'), ''),
            NULLIF(json_extract(payload_json, '$.metadata.source_webspace_id'), ''),
            (SELECT webspace_id FROM conversation_conversations AS conversation
             WHERE conversation.conversation_id=conversation_interactions.conversation_id)
        )=?"""
        params.append(str(webspace_id).strip())
        if assigned_to:
            origin = f"""({origin} OR owner=? OR EXISTS (
                SELECT 1 FROM json_each(payload_json,'$.actions') action
                JOIN json_each(action.value,'$.principal_scope') assignee
                WHERE assignee.value=?
            ))"""
            params.extend((assigned_to, assigned_to))
        clauses.append(origin)
    if str(conversation_id or "").strip():
        clauses.append("conversation_id=?")
        params.append(str(conversation_id).strip())
    clean_statuses = [str(item).strip() for item in statuses or [] if str(item).strip()]
    if clean_statuses:
        clauses.append(f"status IN ({','.join('?' for _ in clean_statuses)})")
        params.extend(clean_statuses)
    if projection_view is not None:
        if projection_view not in {"all", "active", "history"}:
            raise ValueError("unsupported interaction projection view")
        # Filter menus with the same predicate as the exact PA lookup, before
        # applying the bounded page limit.
        clauses.append("NOT adaos_conversation_action_menu(payload_json)")
        # Partition before the bounded query: a large historical archive must
        # not overflow the active-obligation snapshot or trigger hydration.
        # Decision status alone is insufficient: accepted interactions can
        # already have a completed dispatch whose outcome is authoritative.
        historical = """(status IN ('completed','expired','cancelled','superseded') OR EXISTS (
            SELECT 1 FROM conversation_interaction_dispatches AS dispatch
            WHERE dispatch.response_id = COALESCE(
                NULLIF(json_extract(conversation_interactions.payload_json, '$.metadata.accepted_response_id'), ''),
                json_extract(conversation_interactions.payload_json, '$.metadata.latest_response_id'))
            AND dispatch.status IN ('succeeded','failed','cancelled')))"""
        if projection_view != "all":
            clauses.append(historical if projection_view == "history" else f"NOT {historical}")
    if str(due_before or "").strip():
        clauses.append("expires_at IS NOT NULL AND julianday(expires_at)<=julianday(?)")
        params.append(str(due_before).strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 1000)))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        if projection_view is not None:
            con.create_function("adaos_conversation_action_menu", 1,
                                lambda payload: is_conversation_action_menu(_json_load(payload, {})),
                                deterministic=True)
        order = "expires_at ASC, updated_at ASC" if due_before else "updated_at DESC"
        rows = con.execute(
            f"SELECT payload_json FROM conversation_interactions {where} ORDER BY {order} LIMIT ?",
            tuple(params),
        ).fetchall()
    return [_json_load(row["payload_json"], {}) for row in rows]


def configure_interaction_retention(
    interaction_id: str,
    *,
    content_retention_until: float | None,
    audit_retention_until: float | None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Set independent content/audit deadlines without weakening redaction."""

    identifier = str(interaction_id or "").strip()
    if not identifier:
        raise ValueError("interaction_id is required")
    content_until = (
        float(content_retention_until) if content_retention_until is not None else None
    )
    audit_until = float(audit_retention_until) if audit_retention_until is not None else None
    if content_until is None and audit_until is None:
        raise ValueError("at least one interaction retention deadline is required")
    if content_until is not None and audit_until is not None and content_until > audit_until:
        raise ValueError("content retention cannot outlive audit retention")
    if not ensure_schema():
        raise ValueError("durable conversation store is unavailable")
    timestamp = float(now_epoch if now_epoch is not None else time.time())
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        if con.execute(
            "SELECT 1 FROM conversation_interactions WHERE interaction_id=?",
            (identifier,),
        ).fetchone() is None:
            con.rollback()
            raise ValueError(f"interaction not found: {identifier}")
        con.execute(
            """
            INSERT INTO conversation_interaction_retention(
                interaction_id, content_retention_until, audit_retention_until,
                content_state, redaction_receipt_id, updated_at
            ) VALUES(?,?,?,'active',NULL,?)
            ON CONFLICT(interaction_id) DO UPDATE SET
                content_retention_until=excluded.content_retention_until,
                audit_retention_until=excluded.audit_retention_until,
                updated_at=excluded.updated_at
            """,
            (identifier, content_until, audit_until, timestamp),
        )
        con.commit()
    return get_interaction_retention(identifier) or {}


def get_interaction_retention(interaction_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM conversation_interaction_retention WHERE interaction_id=?",
            (str(interaction_id or "").strip(),),
        ).fetchone()
    return dict(row) if row else None


def list_interaction_redaction_receipts(
    interaction_id: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT * FROM conversation_interaction_redaction_receipts
            WHERE interaction_id=? ORDER BY created_at DESC LIMIT ?
            """,
            (str(interaction_id or "").strip(), max(1, min(int(limit), 1000))),
        ).fetchall()
    return [
        {
            **dict(row),
            "counts": _json_load(row["counts_json"], {}),
        }
        for row in rows
    ]


def _interaction_retention_is_terminal(
    con: sqlite3.Connection,
    interaction: Mapping[str, Any],
) -> bool:
    status = str(interaction.get("status") or "").strip()
    rows = con.execute(
        "SELECT status FROM conversation_interaction_dispatches WHERE interaction_id=?",
        (str(interaction.get("interaction_id") or ""),),
    ).fetchall()
    dispatch_statuses = {str(row["status"] or "").strip() for row in rows}
    if dispatch_statuses.intersection({"pending", "dispatching", "dispatched", "running"}):
        return False
    if status in {"completed", "expired", "cancelled", "superseded"}:
        return True
    return bool(dispatch_statuses) and dispatch_statuses.issubset(
        {"succeeded", "failed", "rejected", "cancelled", "outcome_unknown"}
    )


def _interaction_retention_payloads(
    con: sqlite3.Connection,
    interaction_id: str,
) -> dict[str, list[dict[str, Any]]]:
    tables = {
        "interactions": ("conversation_interactions", "created_at"),
        "presentations": ("conversation_interaction_presentations", "created_at"),
        "responses": ("conversation_interaction_responses", "created_at"),
        "dispatches": ("conversation_interaction_dispatches", "created_at"),
    }
    result: dict[str, list[dict[str, Any]]] = {}
    for key, (table, order) in tables.items():
        rows = con.execute(
            f"SELECT payload_json FROM {table} WHERE interaction_id=? ORDER BY {order}",
            (interaction_id,),
        ).fetchall()
        result[key] = [_json_load(row["payload_json"], {}) for row in rows]
    return result


def _redact_interaction_content_with_connection(
    con: sqlite3.Connection,
    interaction: Mapping[str, Any],
    *,
    actor_id: str | None,
    reason: str,
    now_epoch: float,
) -> dict[str, Any]:
    interaction_id = str(interaction.get("interaction_id") or "").strip()
    payloads = _interaction_retention_payloads(con, interaction_id)
    before_digest = _json_digest(payloads)
    receipt_id = f"interaction-redaction.{uuid.uuid4().hex}"
    redaction = {
        "state": "redacted",
        "receipt_id": receipt_id,
        "policy_version": 1,
        "redacted_at": now_epoch,
    }
    metadata = dict(interaction.get("metadata") or {})
    safe_metadata = {
        key: metadata.get(key)
        for key in (
            "semantic_digest",
            "accepted_response_id",
            "latest_response_id",
            "supersedes_interaction_id",
            "supersedes_semantic_digest",
            "superseded_by",
            "superseded_by_semantic_digest",
        )
        if metadata.get(key) is not None
    }
    safe_interaction = {
        key: interaction.get(key)
        for key in (
            "schema",
            "interaction_id",
            "conversation_id",
            "thread_id",
            "owner",
            "status",
            "generation",
            "task_ref",
            "workflow_ref",
            "reply_route_ref",
            "expires_at",
            "created_at",
            "updated_at",
            "completed_at",
        )
        if interaction.get(key) is not None
    }
    safe_interaction["metadata"] = safe_metadata
    safe_interaction["content_redaction"] = redaction
    con.execute(
        "UPDATE conversation_interactions SET payload_json=? WHERE interaction_id=?",
        (_json_dump(safe_interaction), interaction_id),
    )

    for presentation in payloads["presentations"]:
        safe = {
            key: presentation.get(key)
            for key in (
                "schema",
                "presentation_id",
                "interaction_id",
                "interaction_generation",
                "profile_id",
                "profile_version",
                "mode",
                "supported",
                "created_at",
            )
            if presentation.get(key) is not None
        }
        safe["plan_digest"] = _json_digest(presentation.get("plan") or {})
        safe["content_redaction"] = redaction
        con.execute(
            "UPDATE conversation_interaction_presentations SET payload_json=? WHERE presentation_id=?",
            (_json_dump(safe), str(presentation.get("presentation_id") or "")),
        )

    for response in payloads["responses"]:
        safe = {
            key: response.get(key)
            for key in (
                "schema",
                "response_id",
                "interaction_id",
                "interaction_generation",
                "actor_id",
                "status",
                "presentation_id",
                "created_at",
            )
            if response.get(key) is not None
        }
        safe["response_content_digest"] = _json_digest(
            {
                "values": response.get("values"),
                "original_text": response.get("original_text"),
                "consumed_command": response.get("consumed_command"),
            }
        )
        safe["assurance_receipt"] = response.get("assurance_receipt")
        safe["content_redaction"] = redaction
        con.execute(
            "UPDATE conversation_interaction_responses SET payload_json=? WHERE response_id=?",
            (_json_dump(safe), str(response.get("response_id") or "")),
        )

    for dispatch in payloads["dispatches"]:
        safe = {
            key: dispatch.get(key)
            for key in (
                "schema",
                "dispatch_id",
                "interaction_id",
                "interaction_generation",
                "response_id",
                "status",
                "command_digest",
                "attempt_count",
                "created_at",
                "updated_at",
            )
            if dispatch.get(key) is not None
        }
        safe["effect_assertion_digest"] = _json_digest(dispatch.get("effect_assertion") or {})
        safe["outcome_digest"] = _json_digest(dispatch.get("outcome") or {})
        safe["content_redaction"] = redaction
        con.execute(
            "UPDATE conversation_interaction_dispatches SET payload_json=? WHERE dispatch_id=?",
            (_json_dump(safe), str(dispatch.get("dispatch_id") or "")),
        )

    after_payloads = _interaction_retention_payloads(con, interaction_id)
    after_digest = _json_digest(after_payloads)
    counts = {key: len(value) for key, value in payloads.items()}
    con.execute(
        """
        INSERT INTO conversation_interaction_redaction_receipts(
            receipt_id, interaction_id, policy_version, reason, actor_id,
            before_digest, after_digest, counts_json, created_at
        ) VALUES(?,?,?,?,?,?,?,?,?)
        """,
        (
            receipt_id,
            interaction_id,
            1,
            str(reason or "content_retention_expired").strip() or "content_retention_expired",
            str(actor_id or "").strip() or None,
            before_digest,
            after_digest,
            _json_dump(counts),
            now_epoch,
        ),
    )
    con.execute(
        """
        UPDATE conversation_interaction_retention
        SET content_state='redacted', redaction_receipt_id=?, updated_at=?
        WHERE interaction_id=?
        """,
        (receipt_id, now_epoch, interaction_id),
    )
    return {
        "receipt_id": receipt_id,
        "interaction_id": interaction_id,
        "before_digest": before_digest,
        "after_digest": after_digest,
        "counts": counts,
    }


def apply_interaction_retention(
    *,
    now_epoch: float | None = None,
    limit: int = 100,
    actor_id: str | None = "system:interaction-retention",
) -> dict[str, Any]:
    """Apply bounded PA content redaction and later audit erasure.

    Active or effect-ambiguous obligations are never redacted or deleted, even
    when a deadline is due. The scanner reports them for a later retry.
    """

    if not ensure_schema():
        raise ValueError("durable conversation store is unavailable")
    timestamp = float(now_epoch if now_epoch is not None else time.time())
    page_size = max(1, min(int(limit), 1000))
    report: dict[str, Any] = {
        "schema": "adaos.conversation.interaction_retention_report.v1",
        "observed_at": timestamp,
        "scanned": 0,
        "redacted": 0,
        "purged": 0,
        "preserved_active": 0,
        "redaction_receipts": [],
    }
    changed = False
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        policies = con.execute(
            """
            SELECT retention.*
            FROM conversation_interaction_retention AS retention
            JOIN conversation_interactions AS interaction
              ON interaction.interaction_id=retention.interaction_id
            WHERE (retention.audit_retention_until IS NOT NULL
                   AND retention.audit_retention_until<=?)
               OR (retention.content_state='active'
                   AND retention.content_retention_until IS NOT NULL
                   AND retention.content_retention_until<=?)
            ORDER BY
              CASE
                WHEN json_extract(interaction.payload_json, '$.status')
                     IN ('completed', 'expired', 'cancelled', 'superseded')
                  THEN 0
                ELSE 1
              END,
              retention.updated_at,
              retention.interaction_id
            LIMIT ?
            """,
            (timestamp, timestamp, page_size),
        ).fetchall()
        report["scanned"] = len(policies)
        for policy in policies:
            interaction_id = str(policy["interaction_id"] or "")
            row = con.execute(
                "SELECT payload_json FROM conversation_interactions WHERE interaction_id=?",
                (interaction_id,),
            ).fetchone()
            if row is None:
                con.execute(
                    "DELETE FROM conversation_interaction_redaction_receipts WHERE interaction_id=?",
                    (interaction_id,),
                )
                con.execute(
                    "DELETE FROM conversation_interaction_retention WHERE interaction_id=?",
                    (interaction_id,),
                )
                continue
            interaction = _json_load(row["payload_json"], {})
            if not _interaction_retention_is_terminal(con, interaction):
                report["preserved_active"] += 1
                con.execute(
                    "UPDATE conversation_interaction_retention SET updated_at=? WHERE interaction_id=?",
                    (max(timestamp, time.time()), interaction_id),
                )
                continue
            # A pending messenger edit holds a copy of the displayed question.
            # Apply the same deadline as its terminal source, including direct audit erasure.
            con.execute(
                """DELETE FROM conversation_interaction_message_edits WHERE response_id IN
                   (SELECT response_id FROM conversation_interaction_responses WHERE interaction_id=?)""",
                (interaction_id,),
            )
            audit_due = (
                policy["audit_retention_until"] is not None
                and float(policy["audit_retention_until"]) <= timestamp
            )
            if audit_due:
                for table in (
                    "conversation_interaction_presentations",
                    "conversation_interaction_responses",
                    "conversation_interaction_dispatches",
                    "conversation_interaction_redaction_receipts",
                ):
                    con.execute(f"DELETE FROM {table} WHERE interaction_id=?", (interaction_id,))
                con.execute(
                    "DELETE FROM conversation_interaction_retention WHERE interaction_id=?",
                    (interaction_id,),
                )
                con.execute(
                    "DELETE FROM conversation_interactions WHERE interaction_id=?",
                    (interaction_id,),
                )
                report["purged"] += 1
                changed = True
                continue
            content_due = (
                str(policy["content_state"] or "active") == "active"
                and policy["content_retention_until"] is not None
                and float(policy["content_retention_until"]) <= timestamp
            )
            if content_due:
                receipt = _redact_interaction_content_with_connection(
                    con,
                    interaction,
                    actor_id=actor_id,
                    reason="content_retention_expired",
                    now_epoch=timestamp,
                )
                report["redacted"] += 1
                report["redaction_receipts"].append(receipt)
                changed = True
        con.commit()
    if changed:
        _publish_interaction_projection_invalidation("conversation.interaction.changed")
    return report


def append_interaction_presentation(record: Mapping[str, Any]) -> dict[str, Any] | None:
    value = dict(record or {})
    presentation_id = str(value.get("presentation_id") or "").strip()
    if not presentation_id:
        raise ValueError("presentation_id is required")
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT payload_json FROM conversation_interaction_presentations WHERE presentation_id=?",
            (presentation_id,),
        ).fetchone()
        if existing:
            con.rollback()
            return _json_load(existing["payload_json"], {})
        con.execute(
            """
            INSERT INTO conversation_interaction_presentations(
                presentation_id, interaction_id, interaction_generation,
                profile_id, profile_version, mode, supported, payload_json,
                created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                presentation_id,
                str(value.get("interaction_id") or ""),
                int(value.get("interaction_generation") or 0),
                str(value.get("profile_id") or ""),
                int(value.get("profile_version") or 1),
                str(value.get("mode") or ""),
                1 if value.get("supported") else 0,
                _json_dump(value),
                str(value.get("created_at") or ""),
            ),
        )
        con.commit()
    return dict(value)


def latest_interaction_presentation(
    interaction_id: str,
    *,
    profile_id: str | None = None,
    transport: str | None = None,
) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    clause = "interaction_id=?"
    params: list[Any] = [str(interaction_id or "").strip()]
    if str(profile_id or "").strip():
        clause += " AND profile_id=?"
        params.append(str(profile_id).strip())
    if transport:
        clause += " AND json_extract(payload_json, '$.metadata.transport')=?"
        params.append(str(transport).strip().lower())
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            f"SELECT payload_json FROM conversation_interaction_presentations WHERE {clause} ORDER BY created_at DESC LIMIT 1",
            tuple(params),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


def get_interaction_presentation(presentation_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT payload_json FROM conversation_interaction_presentations WHERE presentation_id=?",
            (str(presentation_id or "").strip(),),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


def find_interaction_presentation_by_action_token(token: str) -> dict[str, Any] | None:
    action_token = str(token or "").strip()
    if not action_token or not ensure_schema():
        return None
    # Action tokens are opaque bounded values emitted by the presentation
    # negotiator. The JSON scan is acceptable for the bounded pending set and
    # avoids making a transport callback token an authority-bearing database key.
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """
            SELECT payload_json
            FROM conversation_interaction_presentations
            WHERE payload_json LIKE ?
            ORDER BY created_at DESC
            LIMIT 20
            """,
            (f"%{action_token}%",),
        ).fetchall()
    for row in rows:
        payload = _json_load(row["payload_json"], {})
        if action_token in dict(payload.get("action_tokens") or {}):
            return payload
    return None


def append_interaction_response(record: Mapping[str, Any]) -> dict[str, Any] | None:
    value = dict(record or {})
    response_id = str(value.get("response_id") or "").strip()
    interaction_id = str(value.get("interaction_id") or "").strip()
    idempotency_key = str(value.get("idempotency_key") or "").strip()
    if not response_id or not interaction_id or not idempotency_key:
        raise ValueError("response_id, interaction_id, and idempotency_key are required")
    if not ensure_schema():
        return None
    normalized = _json_dump(value)
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT payload_digest, payload_json FROM conversation_interaction_responses WHERE interaction_id=? AND idempotency_key=?",
            (interaction_id, idempotency_key),
        ).fetchone()
        if existing:
            con.rollback()
            if str(existing["payload_digest"]) != digest:
                raise ValueError("interaction response idempotency conflict")
            duplicate = _json_load(existing["payload_json"], {})
            duplicate["duplicate"] = True
            return duplicate
        con.execute(
            """
            INSERT INTO conversation_interaction_responses(
                response_id, interaction_id, interaction_generation, actor_id,
                status, idempotency_key, supersedes_response_id,
                payload_digest, payload_json, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                response_id,
                interaction_id,
                int(value.get("interaction_generation") or 0),
                str(value.get("actor_id") or ""),
                str(value.get("status") or ""),
                idempotency_key,
                value.get("supersedes_response_id"),
                digest,
                normalized,
                str(value.get("created_at") or ""),
            ),
        )
        con.commit()
    return dict(value)


def commit_interaction_response(
    response: Mapping[str, Any],
    interaction: Mapping[str, Any],
    *,
    expected_generation: int,
    provider_copy: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Commit one response and its interaction CAS in a single transaction.

    A response is a decision record, while the interaction generation is the
    concurrency fence that makes that decision current.  Persisting them in
    separate transactions can leave an orphan decision after a crash or a
    losing concurrent response.  This primitive deliberately owns both writes.

    Idempotent retries are compared by the stable request digest rather than by
    the generated response id.  The returned ``duplicate`` flag therefore also
    covers a retry that raced the original request into this transaction.
    """

    response_value = dict(response or {})
    interaction_value = dict(interaction or {})
    response_id = str(response_value.get("response_id") or "").strip()
    interaction_id = str(response_value.get("interaction_id") or "").strip()
    idempotency_key = str(response_value.get("idempotency_key") or "").strip()
    if not response_id or not interaction_id or not idempotency_key:
        raise ValueError("response_id, interaction_id, and idempotency_key are required")
    if str(interaction_value.get("interaction_id") or "").strip() != interaction_id:
        raise ValueError("response and interaction ids do not match")
    if int(interaction_value.get("generation") or 0) != int(expected_generation) + 1:
        raise ValueError("interaction update must advance generation exactly once")
    if not ensure_schema():
        return None

    normalized_response = _json_dump(response_value)
    response_digest = hashlib.sha256(normalized_response.encode("utf-8")).hexdigest()
    consumed_command = response_value.get("consumed_command")
    dispatch_value: dict[str, Any] | None = None
    if isinstance(consumed_command, Mapping) and consumed_command:
        normalized_command = json.dumps(
            consumed_command,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        dispatch_value = {
            "schema": "adaos.conversation.interaction_dispatch.v1",
            "dispatch_id": f"dispatch:{response_id}",
            "interaction_id": interaction_id,
            "interaction_generation": int(response_value.get("interaction_generation") or 0),
            "response_id": response_id,
            "status": "pending",
            "command": dict(consumed_command),
            "command_digest": "sha256:" + hashlib.sha256(normalized_command.encode("utf-8")).hexdigest(),
            "workflow_ref": interaction_value.get("workflow_ref"),
            "actor_id": str(response_value.get("actor_id") or ""),
            "idempotency_key": f"dispatch:{response_id}",
            "assurance_receipt": response_value.get("assurance_receipt"),
            "attempt_count": 0,
            "lease_owner": None,
            "lease_until": None,
            "outcome": None,
            "created_at": str(response_value.get("created_at") or ""),
            "updated_at": str(response_value.get("created_at") or ""),
        }
    incoming_request_digest = str(
        dict(response_value.get("metadata") or {}).get("request_digest") or ""
    ).strip()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        existing_response = con.execute(
            "SELECT payload_json FROM conversation_interaction_responses WHERE interaction_id=? AND idempotency_key=?",
            (interaction_id, idempotency_key),
        ).fetchone()
        if existing_response:
            stored_response = _json_load(existing_response["payload_json"], {})
            stored_request_digest = str(
                dict(stored_response.get("metadata") or {}).get("request_digest") or ""
            ).strip()
            if not incoming_request_digest or stored_request_digest != incoming_request_digest:
                con.rollback()
                raise ValueError("interaction response idempotency conflict")
            current = con.execute(
                "SELECT payload_json FROM conversation_interactions WHERE interaction_id=?",
                (interaction_id,),
            ).fetchone()
            con.rollback()
            duplicate = dict(stored_response)
            duplicate["duplicate"] = True
            stored_dispatch = con.execute(
                "SELECT payload_json FROM conversation_interaction_dispatches WHERE response_id=?",
                (str(stored_response.get("response_id") or ""),),
            ).fetchone()
            return {
                "interaction": _json_load(current["payload_json"], {}) if current else None,
                "response": duplicate,
                "dispatch": _json_load(stored_dispatch["payload_json"], {}) if stored_dispatch else None,
                "duplicate": True,
            }

        existing_interaction = con.execute(
            "SELECT generation FROM conversation_interactions WHERE interaction_id=?",
            (interaction_id,),
        ).fetchone()
        actual_generation = int(existing_interaction["generation"]) if existing_interaction else -1
        if actual_generation != int(expected_generation):
            con.rollback()
            raise ValueError(
                f"stale interaction generation: expected {expected_generation}, current {actual_generation}"
            )

        con.execute(
            """
            INSERT INTO conversation_interaction_responses(
                response_id, interaction_id, interaction_generation, actor_id,
                status, idempotency_key, supersedes_response_id,
                payload_digest, payload_json, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            """,
            (
                response_id,
                interaction_id,
                int(response_value.get("interaction_generation") or 0),
                str(response_value.get("actor_id") or ""),
                str(response_value.get("status") or ""),
                idempotency_key,
                response_value.get("supersedes_response_id"),
                response_digest,
                normalized_response,
                str(response_value.get("created_at") or ""),
            ),
        )
        if dispatch_value is not None:
            con.execute(
                """
                INSERT INTO conversation_interaction_dispatches(
                    dispatch_id, interaction_id, interaction_generation,
                    response_id, status, command_digest, payload_json,
                    lease_owner, lease_until, attempt_count, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    dispatch_value["dispatch_id"],
                    interaction_id,
                    dispatch_value["interaction_generation"],
                    response_id,
                    dispatch_value["status"],
                    dispatch_value["command_digest"],
                    _json_dump(dispatch_value),
                    None,
                    None,
                    0,
                    dispatch_value["created_at"],
                    dispatch_value["updated_at"],
                ),
            )
        con.execute(
            """
            UPDATE conversation_interactions SET
                conversation_id=?, thread_id=?, owner=?, status=?, generation=?,
                task_ref_json=?, workflow_ref_json=?, reply_route_ref_json=?,
                expires_at=?, payload_json=?, updated_at=?, completed_at=?
            WHERE interaction_id=? AND generation=?
            """,
            (
                str(interaction_value.get("conversation_id") or ""),
                interaction_value.get("thread_id"),
                str(interaction_value.get("owner") or ""),
                str(interaction_value.get("status") or ""),
                int(interaction_value.get("generation") or 0),
                _json_dump(interaction_value.get("task_ref")) if interaction_value.get("task_ref") is not None else None,
                _json_dump(interaction_value.get("workflow_ref")) if interaction_value.get("workflow_ref") is not None else None,
                _json_dump(interaction_value.get("reply_route_ref")) if interaction_value.get("reply_route_ref") is not None else None,
                interaction_value.get("expires_at"),
                _json_dump(interaction_value),
                str(interaction_value.get("updated_at") or ""),
                interaction_value.get("completed_at"),
                interaction_id,
                int(expected_generation),
            ),
        )
        expected_changes = 3 if dispatch_value is not None else 2
        if con.total_changes != expected_changes:
            con.rollback()
            raise ValueError("interaction response transaction did not close every required write")
        if provider_copy is not None and dispatch_value is not None:
            interaction_updates.record(con, response_id, provider_copy)
        con.commit()
    _publish_interaction_projection_invalidation("conversation.interaction.responded")
    if provider_copy is not None:
        interaction_updates.wake()
    return {
        "interaction": dict(interaction_value),
        "response": dict(response_value),
        "dispatch": dict(dispatch_value) if dispatch_value is not None else None,
        "duplicate": False,
    }


def get_interaction_response_by_idempotency(
    interaction_id: str,
    idempotency_key: str,
) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT payload_json FROM conversation_interaction_responses WHERE interaction_id=? AND idempotency_key=?",
            (str(interaction_id or "").strip(), str(idempotency_key or "").strip()),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


def get_interaction_response(response_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT payload_json FROM conversation_interaction_responses WHERE response_id=?",
            (str(response_id or "").strip(),),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


def list_interaction_responses(interaction_id: str) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT payload_json FROM conversation_interaction_responses WHERE interaction_id=? ORDER BY created_at, response_id",
            (str(interaction_id or "").strip(),),
        ).fetchall()
    return [_json_load(row["payload_json"], {}) for row in rows]


def get_interaction_dispatch(
    *,
    dispatch_id: str | None = None,
    response_id: str | None = None,
) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    if str(dispatch_id or "").strip():
        field, value = "dispatch_id", str(dispatch_id).strip()
    elif str(response_id or "").strip():
        field, value = "response_id", str(response_id).strip()
    else:
        raise ValueError("dispatch_id or response_id is required")
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            f"SELECT payload_json FROM conversation_interaction_dispatches WHERE {field}=?",
            (value,),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


def list_interaction_dispatches(
    *,
    statuses: Sequence[str] = (),
    executor: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Return a bounded dispatch work set for deterministic reconciliation."""

    if not ensure_schema():
        return []
    selected_statuses = list(
        dict.fromkeys(str(item or "").strip() for item in statuses if str(item or "").strip())
    )
    if len(selected_statuses) > 16:
        raise ValueError("interaction dispatch status filter is too broad")
    safe_limit = max(1, min(int(limit or 200), 1000))
    clauses: list[str] = []
    params: list[Any] = []
    if selected_statuses:
        placeholders = ",".join("?" for _ in selected_statuses)
        clauses.append(f"status IN ({placeholders})")
        params.extend(selected_statuses)
    if executor:
        clauses.append("json_extract(payload_json, '$.command.semantics.executor')=?")
        params.append(executor)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    params.append(safe_limit)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT payload_json FROM conversation_interaction_dispatches
            {where}
            ORDER BY updated_at, dispatch_id
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [_json_load(row["payload_json"], {}) for row in rows]


def pending_prototype_launch_notifications(*, before: str, now: str) -> list[dict[str, Any]]:
    """Find current signed web Prototype decisions whose first dispatch has not begun."""
    if not ensure_schema():
        return []
    with _sql().connect(read_only=True) as con:
        rows = con.execute(
            """
            SELECT d.interaction_id, d.response_id
              FROM conversation_interaction_dispatches d
              JOIN conversation_interactions i USING(interaction_id)
              JOIN conversation_interaction_responses r USING(response_id, interaction_id)
             WHERE d.status='pending' AND d.attempt_count=0 AND d.updated_at <= ?
               AND i.owner='skill:builder_skill' AND i.status='answered' AND i.expires_at > ?
               AND i.generation=r.interaction_generation+1 AND r.status='answered'
               AND json_extract(i.payload_json, '$.metadata.latest_response_id')=r.response_id
               AND json_type(i.payload_json, '$.metadata.proposal_digest')='text'
               AND json_extract(r.payload_json, '$.metadata.io_type')='web'
               AND json_extract(r.payload_json, '$.assurance_receipt.admitted')=1
               AND json_extract(d.payload_json, '$.command.command')='builder.prototype.edit'
             ORDER BY d.updated_at, d.dispatch_id LIMIT 20
            """,
            (before, now),
        ).fetchall()
    return [
        {"interaction": {"interaction_id": interaction_id}, "response": {"response_id": response_id}}
        for interaction_id, response_id in rows
    ]


def claim_interaction_dispatch(
    response_id: str,
    *,
    lease_owner: str,
    lease_seconds: float = 30.0,
    reconciliation_contract: str | None = None,
    now_epoch: float | None = None,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    response_key = str(response_id or "").strip()
    owner = str(lease_owner or "").strip()
    if not response_key or not owner:
        raise ValueError("response_id and lease_owner are required")
    if not ensure_schema():
        return None
    current_epoch = float(time.time() if now_epoch is None else now_epoch)
    timestamp = str(now_iso or time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(current_epoch)))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT * FROM conversation_interaction_dispatches WHERE response_id=?",
            (response_key,),
        ).fetchone()
        if row is None:
            con.rollback()
            return None
        record = _json_load(row["payload_json"], {})
        status = str(record.get("status") or "")
        if status not in {"pending", "dispatching"}:
            con.rollback()
            return record
        active_lease = float(row["lease_until"] or 0) > current_epoch
        if status == "dispatching" and active_lease:
            con.rollback()
            raise ValueError("interaction dispatch already has an active executor lease")
        if status == "dispatching" and not active_lease:
            contract = str(reconciliation_contract or "").strip()
            workflow_ref = record.get("workflow_ref")
            command = dict(record.get("command") or {})
            semantics = dict(command.get("semantics") or {})
            governed_workflow_replay = (
                contract == "adaos.governed_workflow.dispatch_replay.v1"
                and isinstance(workflow_ref, Mapping)
                and bool(str(workflow_ref.get("id") or "").strip())
            )
            artifact_update_replay = (
                contract == "adaos.artifact_subscription_update.dispatch_replay.v1"
                and str(semantics.get("executor") or "") == "artifact_subscription_update"
                and str(command.get("command") or "")
                == "runtime_compatibility.execute_exact_update"
                and str(dict(semantics.get("effect_ref") or {}).get("digest") or "").startswith(
                    "sha256:"
                )
            )
            semantic_option_replay = (
                contract == "adaos.builder.semantic_option_set.replay.v1"
                and semantics.get("executor") == "builder.semantic_options"
                and (
                    (command.get("command") == "builder.semantic.option.accept"
                     and str((semantics.get("effect_ref") or {}).get("digest") or "").startswith("sha256:"))
                    or (command.get("command") == "builder.semantic.option.refine" and command.get("value") == "refine")
                )
            )
            if not (governed_workflow_replay or artifact_update_replay or semantic_option_replay):
                con.rollback()
                raise ValueError(
                    "expired interaction dispatch lease requires an admitted reconciliation contract"
                )
        if int(record.get("attempt_count") or 0) >= 5:
            con.rollback()
            raise ValueError("interaction dispatch attempt budget is exhausted")
        record.update(
            {
                "status": "dispatching",
                "lease_owner": owner,
                "lease_until": current_epoch + max(1.0, float(lease_seconds)),
                "attempt_count": int(record.get("attempt_count") or 0) + 1,
                "updated_at": timestamp,
            }
        )
        con.execute(
            """
            UPDATE conversation_interaction_dispatches
            SET status=?, payload_json=?, lease_owner=?, lease_until=?,
                attempt_count=?, updated_at=?
            WHERE dispatch_id=?
            """,
            (
                record["status"],
                _json_dump(record),
                owner,
                record["lease_until"],
                record["attempt_count"],
                timestamp,
                record["dispatch_id"],
            ),
        )
        con.commit()
    _publish_interaction_projection_invalidation("conversation.interaction.dispatch.changed")
    return record


def complete_interaction_dispatch(
    dispatch_id: str,
    *,
    lease_owner: str,
    status: str,
    outcome: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    allowed = {
        "dispatched", "succeeded", "failed", "rejected", "input_required",
        "outcome_unknown", "cancelled",
    }
    selected_status = str(status or "").strip()
    if selected_status not in allowed:
        raise ValueError("invalid interaction dispatch completion status")
    identifier = str(dispatch_id or "").strip()
    owner = str(lease_owner or "").strip()
    if not identifier or not owner:
        raise ValueError("dispatch_id and lease_owner are required")
    if not ensure_schema():
        return None
    current_epoch = float(time.time() if now_epoch is None else now_epoch)
    timestamp = str(now_iso or time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(current_epoch)))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT * FROM conversation_interaction_dispatches WHERE dispatch_id=?",
            (identifier,),
        ).fetchone()
        if row is None:
            con.rollback()
            return None
        record = _json_load(row["payload_json"], {})
        existing_status = str(record.get("status") or "")
        if existing_status == "pending":
            con.rollback()
            raise ValueError("interaction dispatch must be claimed before completion")
        if existing_status == "dispatched" and selected_status != "dispatched":
            expected_attempt = str(dict(record.get("outcome") or {}).get("attempt_id") or "")
            supplied_attempt = str(dict(outcome or {}).get("attempt_id") or "")
            if not expected_attempt or supplied_attempt != expected_attempt:
                con.rollback()
                raise ValueError("interaction dispatch outcome does not match activity attempt")
        elif existing_status not in {"pending", "dispatching"}:
            con.rollback()
            if existing_status != selected_status:
                raise ValueError("interaction dispatch already has another outcome")
            return record
        if existing_status == "dispatching" and str(row["lease_owner"] or "") != owner:
            con.rollback()
            raise ValueError("interaction dispatch completion owner does not match lease")
        if selected_status == "succeeded":
            validate_effect_assertion(
                dict(record.get("command") or {}).get("semantics") or {},
                outcome,
            )
        record.update(
            {
                "status": selected_status,
                "lease_owner": None,
                "lease_until": None,
                "outcome": dict(outcome or {}),
                "updated_at": timestamp,
            }
        )
        con.execute(
            """
            UPDATE conversation_interaction_dispatches
            SET status=?, payload_json=?, lease_owner=NULL, lease_until=NULL,
                updated_at=? WHERE dispatch_id=?
            """,
            (selected_status, _json_dump(record), timestamp, identifier),
        )
        edit_due = interaction_updates.observe_outcome(con, record["response_id"], selected_status)
        con.commit()
    if edit_due:
        interaction_updates.wake()
    _publish_interaction_projection_invalidation("conversation.interaction.dispatch.changed")
    return record


def reject_interaction_dispatch_if_pending(
    response_id: str,
    *,
    reason_code: str,
    now_iso: str,
) -> dict[str, Any] | None:
    """Terminally reject only an unclaimed dispatch during reconciliation."""

    response = str(response_id or "").strip()
    reason = str(reason_code or "").strip()
    if not response or not reason:
        raise ValueError("response_id and reason_code are required")
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT * FROM conversation_interaction_dispatches WHERE response_id=?",
            (response,),
        ).fetchone()
        if row is None:
            con.rollback()
            return None
        record = _json_load(row["payload_json"], {})
        if str(record.get("status") or "") != "pending":
            con.rollback()
            return record
        record.update(
            {
                "status": "rejected",
                "lease_owner": None,
                "lease_until": None,
                "outcome": {"reason_code": reason},
                "updated_at": str(now_iso),
            }
        )
        con.execute(
            """
            UPDATE conversation_interaction_dispatches
            SET status='rejected', payload_json=?, lease_owner=NULL,
                lease_until=NULL, updated_at=? WHERE response_id=? AND status='pending'
            """,
            (_json_dump(record), str(now_iso), response),
        )
        if con.total_changes != 1:
            con.rollback()
            return get_interaction_dispatch(response_id=response)
        edit_due = interaction_updates.observe_outcome(con, response, "rejected")
        con.commit()
    if edit_due:
        interaction_updates.wake()
    _publish_interaction_projection_invalidation("conversation.interaction.dispatch.changed")
    return record


def save_intent_proposal(record: Mapping[str, Any], *, create_only: bool = False) -> dict[str, Any] | None:
    value = dict(record or {})
    proposal_id = str(value.get("proposal_id") or "").strip()
    if not proposal_id:
        raise ValueError("proposal_id is required")
    if not ensure_schema():
        return None
    payload = _json_dump(value)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT payload_json FROM conversation_intent_proposals WHERE proposal_id=?",
            (proposal_id,),
        ).fetchone()
        if existing and create_only:
            con.rollback()
            current = _json_load(existing["payload_json"], {})
            if current != value:
                raise ValueError("intent proposal idempotency conflict")
            return current
        con.execute(
            """
            INSERT INTO conversation_intent_proposals(
                proposal_id, conversation_id, source_message_id, disposition,
                supersedes_proposal_id, payload_json, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(proposal_id) DO UPDATE SET
                disposition=excluded.disposition,
                supersedes_proposal_id=excluded.supersedes_proposal_id,
                payload_json=excluded.payload_json,
                updated_at=excluded.updated_at
            """,
            (
                proposal_id,
                str(value.get("conversation_id") or ""),
                str(value.get("source_message_id") or ""),
                str(value.get("disposition") or ""),
                value.get("supersedes_proposal_id"),
                payload,
                str(value.get("created_at") or ""),
                str(value.get("updated_at") or ""),
            ),
        )
        con.commit()
    return value


def get_intent_proposal(proposal_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT payload_json FROM conversation_intent_proposals WHERE proposal_id=?",
            (str(proposal_id or "").strip(),),
        ).fetchone()
    return _json_load(row["payload_json"], {}) if row else None


def list_intent_proposals(
    conversation_id: str,
    *,
    source_message_id: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    query = "SELECT payload_json FROM conversation_intent_proposals WHERE conversation_id=?"
    params: list[Any] = [str(conversation_id or "").strip()]
    if source_message_id:
        query += " AND source_message_id=?"
        params.append(str(source_message_id).strip())
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(max(1, min(1000, int(limit))))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(query, params).fetchall()
    return [_json_load(row["payload_json"], {}) for row in rows]


def upsert_dialog_channel(
    *,
    webspace_id: str,
    channel_id: str,
    label: str | None = None,
    owner: str | None = None,
    conversation_id: str | None = None,
    active_agent_id: str | None = None,
    default_skill: str | None = None,
    default_tool: str | None = None,
    route_id: str | None = None,
    status: str = "active",
    policy: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    ts: float | None = None,
) -> bool:
    if not ensure_schema():
        return False
    now = float(ts or time.time())
    policy_json = _json_dump(dict(policy or {}))
    meta_json = _json_dump(dict(meta or {}))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        current = con.execute(
            """
            SELECT label, owner, conversation_id, active_agent_id,
                   default_skill, default_tool, route_id, status,
                   policy_json, meta_json
            FROM conversation_dialog_channels
            WHERE webspace_id=? AND channel_id=?
            """,
            (webspace_id, channel_id),
        ).fetchone()
        if current is not None:
            incoming = {
                "label": label,
                "owner": owner,
                "conversation_id": conversation_id,
                "active_agent_id": active_agent_id,
                "default_skill": default_skill,
                "default_tool": default_tool,
                "route_id": route_id,
            }
            unchanged = all(
                current[name] == (value if value is not None else current[name])
                for name, value in incoming.items()
            ) and (
                str(current["status"] or "") == str(status or "")
                and str(current["policy_json"] or "") == policy_json
                and str(current["meta_json"] or "") == meta_json
            )
            if unchanged:
                return True
        con.execute(
            """
            INSERT INTO conversation_dialog_channels(
                webspace_id, channel_id, label, owner, conversation_id, active_agent_id,
                default_skill, default_tool, route_id, status, updated_at, policy_json, meta_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(webspace_id, channel_id) DO UPDATE SET
                label=COALESCE(excluded.label, conversation_dialog_channels.label),
                owner=COALESCE(excluded.owner, conversation_dialog_channels.owner),
                conversation_id=COALESCE(excluded.conversation_id, conversation_dialog_channels.conversation_id),
                active_agent_id=COALESCE(excluded.active_agent_id, conversation_dialog_channels.active_agent_id),
                default_skill=COALESCE(excluded.default_skill, conversation_dialog_channels.default_skill),
                default_tool=COALESCE(excluded.default_tool, conversation_dialog_channels.default_tool),
                route_id=COALESCE(excluded.route_id, conversation_dialog_channels.route_id),
                status=excluded.status,
                updated_at=excluded.updated_at,
                policy_json=excluded.policy_json,
                meta_json=excluded.meta_json
            """,
            (
                webspace_id,
                channel_id,
                label,
                owner,
                conversation_id,
                active_agent_id,
                default_skill,
                default_tool,
                route_id,
                status,
                now,
                policy_json,
                meta_json,
            ),
        )
        con.commit()
    return True


def get_dialog_channel(webspace_id: str, channel_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            """
            SELECT * FROM conversation_dialog_channels
            WHERE webspace_id=? AND channel_id=?
            """,
            (webspace_id, channel_id),
        ).fetchone()
    if not row:
        return None
    return {
        "webspace_id": row["webspace_id"],
        "channel_id": row["channel_id"],
        "id": row["channel_id"],
        "label": row["label"],
        "owner": row["owner"],
        "conversation_id": row["conversation_id"],
        "active_agent_id": row["active_agent_id"],
        "default_skill": row["default_skill"],
        "default_tool": row["default_tool"],
        "route_id": row["route_id"],
        "status": row["status"],
        "policy": _json_load(row["policy_json"], {}),
        "meta": _json_load(row["meta_json"], {}),
    }


def list_dialog_channels(webspace_id: str, *, include_inactive: bool = False) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where = ["webspace_id=?"]
    params: list[Any] = [webspace_id]
    if not include_inactive:
        where.append("status='active'")
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT * FROM conversation_dialog_channels
            WHERE {' AND '.join(where)}
            ORDER BY
                CASE channel_id
                    WHEN 'general' THEN 0
                    WHEN 'conversational' THEN 1
                    WHEN 'builder' THEN 2
                    ELSE 10
                END,
                channel_id COLLATE NOCASE
            """,
            params,
        ).fetchall()
    return [
        {
            "webspace_id": row["webspace_id"],
            "channel_id": row["channel_id"],
            "id": row["channel_id"],
            "label": row["label"],
            "owner": row["owner"],
            "conversation_id": row["conversation_id"],
            "active_agent_id": row["active_agent_id"],
            "default_skill": row["default_skill"],
            "default_tool": row["default_tool"],
            "route_id": row["route_id"],
            "status": row["status"],
            "policy": _json_load(row["policy_json"], {}),
            "meta": _json_load(row["meta_json"], {}),
        }
        for row in rows
    ]


def upsert_dialog_frame(
    *,
    webspace_id: str,
    frame_id: str,
    kind: str = "slot_collection",
    state: str = "collecting",
    owner: str | None = None,
    conversation_id: str | None = None,
    slots: Mapping[str, Any] | None = None,
    required_slots: list[str] | tuple[str, ...] = (),
    validation: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    updated_at: float | None = None,
) -> bool:
    if not ensure_schema():
        return False
    now = float(updated_at or time.time())
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.execute(
            """
            INSERT INTO conversation_dialog_frames(
                webspace_id, frame_id, kind, state, owner, conversation_id,
                slots_json, required_slots_json, validation_json, policy_json,
                updated_at, meta_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(webspace_id) DO UPDATE SET
                frame_id=excluded.frame_id,
                kind=excluded.kind,
                state=excluded.state,
                owner=excluded.owner,
                conversation_id=excluded.conversation_id,
                slots_json=excluded.slots_json,
                required_slots_json=excluded.required_slots_json,
                validation_json=excluded.validation_json,
                policy_json=excluded.policy_json,
                updated_at=excluded.updated_at,
                meta_json=excluded.meta_json
            """,
            (
                webspace_id,
                frame_id,
                kind,
                state,
                owner,
                conversation_id,
                _json_dump(dict(slots or {})),
                _json_dump([str(item) for item in required_slots if str(item or "").strip()]),
                _json_dump(dict(validation or {})),
                _json_dump(dict(policy or {})),
                now,
                _json_dump(dict(meta or {})),
            ),
        )
        con.commit()
    return True


def get_dialog_frame(webspace_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM conversation_dialog_frames WHERE webspace_id=?",
            (webspace_id,),
        ).fetchone()
    if row is None:
        return None
    return {
        "webspace_id": row["webspace_id"],
        "frame_id": row["frame_id"],
        "kind": row["kind"],
        "state": row["state"],
        "owner": row["owner"],
        "conversation_id": row["conversation_id"],
        "slots": _json_load(row["slots_json"], {}),
        "required_slots": tuple(_json_load(row["required_slots_json"], [])),
        "validation": _json_load(row["validation_json"], {}),
        "policy": _json_load(row["policy_json"], {}),
        "updated_at": row["updated_at"],
        "meta": _json_load(row["meta_json"], {}),
    }


def clear_dialog_frame(webspace_id: str | None = None) -> int:
    if not ensure_schema():
        return 0
    with _sql().connect() as con:  # type: ignore[union-attr]
        if webspace_id:
            cur = con.execute("DELETE FROM conversation_dialog_frames WHERE webspace_id=?", (webspace_id,))
        else:
            cur = con.execute("DELETE FROM conversation_dialog_frames")
        con.commit()
        return int(cur.rowcount or 0)


def set_active_dialog_channel(
    *,
    webspace_id: str,
    channel_id: str,
    conversation_id: str | None = None,
    active_agent_id: str | None = None,
    status: str = "active",
    meta: Mapping[str, Any] | None = None,
    ts: float | None = None,
    snapshot_at: float | None = None,
    explicit_selection: bool = False,
) -> bool:
    """Keep the latest selection when an asynchronous desktop projection arrives late."""
    if not ensure_schema():
        return False
    ws = str(webspace_id or "").strip() or "default"
    cid = str(channel_id or "").strip() or "general"
    now = float(snapshot_at if snapshot_at is not None else (ts or time.time()))
    normalized_conversation_id = str(conversation_id or "").strip() or None
    normalized_agent_id = str(active_agent_id or "").strip() or None
    normalized_status = str(status or "active").strip() or "active"
    meta_payload = dict(meta or {})
    meta_json = _json_dump(meta_payload)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        current = con.execute(
            """
            SELECT channel_id, conversation_id, active_agent_id, status, meta_json
            FROM conversation_active_dialog_channels
            WHERE webspace_id=?
            """,
            (ws,),
        ).fetchone()
        if current is not None and not explicit_selection:
            current_meta = _json_load(current["meta_json"], {})
            comparable_current_meta = (
                dict(current_meta) if isinstance(current_meta, Mapping) else {}
            )
            comparable_next_meta = dict(meta_payload)
            # ``event`` describes why a projection was emitted, not a change
            # in active dialog identity. Snapshot/replay events must not turn
            # an unchanged selection into another ledger write.
            comparable_current_meta.pop("event", None)
            comparable_next_meta.pop("event", None)
            if (
                str(current["channel_id"] or "") == cid
                and current["conversation_id"]
                == (
                    normalized_conversation_id
                    if normalized_conversation_id is not None
                    else current["conversation_id"]
                )
                and current["active_agent_id"]
                == (
                    normalized_agent_id
                    if normalized_agent_id is not None
                    else current["active_agent_id"]
                )
                and str(current["status"] or "") == normalized_status
                and comparable_current_meta == comparable_next_meta
            ):
                return True
        con.execute(
            """
            INSERT INTO conversation_active_dialog_channels(
                webspace_id, channel_id, conversation_id, active_agent_id,
                status, updated_at, meta_json
            ) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(webspace_id) DO UPDATE SET
                channel_id=excluded.channel_id,
                conversation_id=COALESCE(excluded.conversation_id, conversation_active_dialog_channels.conversation_id),
                active_agent_id=COALESCE(excluded.active_agent_id, conversation_active_dialog_channels.active_agent_id),
                status=excluded.status,
                updated_at=excluded.updated_at,
                meta_json=excluded.meta_json
            WHERE ? OR excluded.updated_at > conversation_active_dialog_channels.updated_at
                OR (excluded.updated_at = conversation_active_dialog_channels.updated_at
                    AND excluded.channel_id = conversation_active_dialog_channels.channel_id
                    AND excluded.active_agent_id IS conversation_active_dialog_channels.active_agent_id
                    AND excluded.conversation_id IS conversation_active_dialog_channels.conversation_id)
            """,
            (
                ws,
                cid,
                normalized_conversation_id,
                normalized_agent_id,
                normalized_status,
                now,
                meta_json,
                snapshot_at is None,
            ),
        )
        con.commit()
    return True


def get_active_dialog_channel(webspace_id: str) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    ws = str(webspace_id or "").strip() or "default"
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            """
            SELECT * FROM conversation_active_dialog_channels
            WHERE webspace_id=? AND status='active'
            """,
            (ws,),
        ).fetchone()
    if not row:
        return None
    return {
        "webspace_id": row["webspace_id"],
        "channel_id": row["channel_id"],
        "id": row["channel_id"],
        "conversation_id": row["conversation_id"],
        "active_agent_id": row["active_agent_id"],
        "status": row["status"],
        "updated_at": row["updated_at"],
        "meta": _json_load(row["meta_json"], {}),
    }


def latest_dialog_channel_for_webspace(
    webspace_id: str, *, exclude_messenger: bool = False
) -> dict[str, Any] | None:
    """Find a historical selection, optionally excluding messenger-scoped turns."""
    if not ensure_schema():
        return None
    ws = str(webspace_id or "").strip() or "default"
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            """
            SELECT webspace_id, channel_id, conversation_id, owner, actor_id,
                   actor_label, actor_icon, route_id, ts
            FROM conversation_messages
            WHERE webspace_id=? AND COALESCE(channel_id, '') <> ''
              AND (? = 0 OR COALESCE(LOWER(TRIM(route_id)), '') NOT IN ('telegram', 'max'))
            ORDER BY ts DESC, created_at DESC
            LIMIT 1
            """,
            (ws, exclude_messenger),
        ).fetchone()
    if not row:
        return None
    return {
        "webspace_id": row["webspace_id"],
        "channel_id": row["channel_id"],
        "id": row["channel_id"],
        "conversation_id": row["conversation_id"],
        "owner": row["owner"],
        "active_agent_id": row["actor_id"],
        "active_agent_label": row["actor_label"],
        "active_agent_icon": row["actor_icon"],
        "route_id": row["route_id"],
        "ts": row["ts"],
        "status": "active",
        "meta": {"source": "latest_message"},
    }


def upsert_agent(record: Mapping[str, Any], *, source: str = "runtime") -> bool:
    from adaos.services.companion.policy import agent_available

    if not agent_available(record):
        return False
    if not ensure_schema():
        return False
    agent_id = str(record.get("id") or record.get("agent_id") or "").strip()
    label = str(record.get("label") or record.get("name") or agent_id).strip()
    owner = str(record.get("owner") or "").strip()
    if not agent_id or not label or not owner:
        return False
    aliases = record.get("aliases")
    if not isinstance(aliases, list | tuple):
        aliases = []
    voice_profile = record.get("voice_profile")
    if not isinstance(voice_profile, Mapping):
        voice_profile = {}
    meta = {
        key: value
        for key, value in dict(record).items()
        if key
        not in {
            "id",
            "agent_id",
            "label",
            "name",
            "owner",
            "channel_id",
            "skill",
            "skill_id",
            "kind",
            "character_id",
            "aliases",
            "gender",
            "voice",
            "icon",
            "voice_profile",
            "source",
            "policy",
        }
    }
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.execute(
            """
            INSERT INTO conversation_agent_registry(
                agent_id, label, owner, channel_id, skill_id, kind, character_id,
                aliases_json, gender, voice, icon, voice_profile_json, source,
                status, updated_at, policy_json, meta_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(agent_id) DO UPDATE SET
                label=excluded.label,
                owner=excluded.owner,
                channel_id=excluded.channel_id,
                skill_id=excluded.skill_id,
                kind=excluded.kind,
                character_id=excluded.character_id,
                aliases_json=excluded.aliases_json,
                gender=excluded.gender,
                voice=excluded.voice,
                icon=excluded.icon,
                voice_profile_json=excluded.voice_profile_json,
                source=excluded.source,
                status=excluded.status,
                updated_at=excluded.updated_at,
                policy_json=excluded.policy_json,
                meta_json=excluded.meta_json
            """,
            (
                agent_id,
                label,
                owner,
                str(record.get("channel_id") or "").strip() or None,
                str(record.get("skill") or record.get("skill_id") or "").strip() or None,
                str(record.get("kind") or "agent").strip() or "agent",
                str(record.get("character_id") or "").strip() or None,
                _json_dump([str(item).strip() for item in aliases if str(item or "").strip()]),
                str(record.get("gender") or "").strip() or None,
                str(record.get("voice") or "").strip() or None,
                str(record.get("icon") or "").strip() or None,
                _json_dump(dict(voice_profile)),
                str(record.get("source") or source or "runtime").strip() or "runtime",
                "active",
                time.time(),
                _json_dump(dict(record.get("policy") or {})),
                _json_dump(meta),
            ),
        )
        con.commit()
    return True


def seed_agents(records: list[Mapping[str, Any]], *, source: str = "runtime") -> int:
    count = 0
    for record in records:
        try:
            if upsert_agent(record, source=str(record.get("source") or source)):
                count += 1
        except Exception:
            continue
    return count


def list_agents(*, channel_id: str | None = None, include_inactive: bool = False) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where = []
    params: list[Any] = []
    if channel_id:
        where.append("channel_id=?")
        params.append(channel_id)
    if not include_inactive:
        where.append("status='active'")
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT * FROM conversation_agent_registry
            {sql_where}
            ORDER BY CASE WHEN channel_id='general' THEN 0 ELSE 1 END, label COLLATE NOCASE
            """,
            params,
        ).fetchall()
    from adaos.services.companion.policy import agent_available

    return [agent for row in rows if agent_available(agent := _row_to_agent(row))]


def append_message(
    *,
    conversation_id: str,
    thread_id: str | None = None,
    webspace_id: str,
    channel_id: str,
    owner: str,
    role: str,
    text: str,
    payload: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    actor_icon: str | None = None,
    route_id: str | None = None,
    request_id: str | None = None,
    turn_trace_id: str | None = None,
    idempotency_key: str | None = None,
    retention_class: str = "normal",
    retention_until: float | None = None,
    redaction_state: str = "active",
    redacted_at: float | None = None,
    redaction_reason: str | None = None,
    ts: float | None = None,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    if connection is None and not ensure_schema():
        return None
    now = float(ts or time.time())
    message_payload = dict(payload or {})
    message_id = _normalize_id(message_payload.get("id"), "m")
    idem = str(idempotency_key or "").strip() or None
    with (nullcontext(connection) if connection is not None else _sql().connect()) as con:
        con.row_factory = sqlite3.Row
        try:
            if connection is None:
                con.execute("BEGIN IMMEDIATE")
            if idem:
                existing = con.execute(
                    """
                    SELECT *
                    FROM conversation_messages
                    WHERE conversation_id=? AND idempotency_key=?
                    """,
                    (conversation_id, idem),
                ).fetchone()
                if existing:
                    if connection is None:
                        con.rollback()
                    return _row_to_message(existing)
            existing_id = con.execute(
                """
                SELECT *
                FROM conversation_messages
                WHERE message_id=?
                """,
                (message_id,),
            ).fetchone()
            if existing_id:
                if connection is None:
                    con.rollback()
                return _row_to_message(existing_id)
            max_seq = con.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM conversation_messages WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
            seq = int(max_seq or 0) + 1
            con.execute(
                """
                INSERT INTO conversation_messages(
                    message_id, conversation_id, thread_id, seq, webspace_id, channel_id, owner,
                    actor_id, actor_label, actor_icon, role, text, route_id, ts,
                    request_id, turn_trace_id, idempotency_key, retention_class,
                    retention_until, redaction_state, redacted_at, redaction_reason,
                    payload_json, meta_json, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    message_id,
                    conversation_id,
                    str(thread_id or "").strip() or None,
                    seq,
                    webspace_id,
                    channel_id,
                    owner,
                    actor_id,
                    actor_label,
                    actor_icon,
                    role,
                    text,
                    route_id,
                    now,
                    request_id,
                    turn_trace_id,
                    idem,
                    str(retention_class or "normal").strip() or "normal",
                    retention_until,
                    str(redaction_state or "active").strip() or "active",
                    redacted_at,
                    str(redaction_reason or "").strip() or None,
                    _json_dump(message_payload),
                    _json_dump(dict(meta or {})),
                    now,
                ),
            )
            _message_fts_upsert(
                con,
                message_id=message_id,
                conversation_id=conversation_id,
                thread_id=str(thread_id or "").strip() or None,
                webspace_id=webspace_id,
                channel_id=channel_id,
                owner=owner,
                role=role,
                text=text,
                # The durable INSERT above established a new identity in this
                # transaction. FTS has no index on message_id: deleting an
                # absent row here would scan the complete conversation corpus.
                replace_existing=False,
            )
            if connection is None:
                con.commit()
        except Exception:
            if connection is None:
                con.rollback()
            raise
    message_payload.update(
        {
            "id": message_id,
            "from": role,
            "text": text,
            "ts": now,
            "seq": seq,
            "conversation_id": conversation_id,
            "thread_id": str(thread_id or "").strip() or None,
            "dialog_channel_id": channel_id,
            "retention_class": str(retention_class or "normal").strip() or "normal",
            "retention_until": retention_until,
            "redaction_state": str(redaction_state or "active").strip() or "active",
            "redacted_at": redacted_at,
            "redaction_reason": str(redaction_reason or "").strip() or None,
        }
    )
    if actor_id:
        message_payload.setdefault("active_agent_id", actor_id)
    if actor_label:
        message_payload.setdefault("active_agent_label", actor_label)
    if actor_icon:
        message_payload.setdefault("active_agent_icon", actor_icon)
    if meta:
        for field in (
            "active_agent_id",
            "active_agent_label",
            "active_agent_icon",
            "active_agent_avatar_ref",
            "active_agent_gender",
            "active_agent_voice",
        ):
            value = meta.get(field)
            if isinstance(value, str) and value.strip():
                message_payload.setdefault(field, value.strip())
    if turn_trace_id:
        message_payload["turn_trace_id"] = turn_trace_id
    if meta:
        message_payload["_meta"] = dict(meta)
    return message_payload


def append_messages_batch(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Append idempotent ledger messages with one SQLite write transaction."""
    if not messages or not ensure_schema():
        return []
    rows: list[sqlite3.Row] = []
    next_seq: dict[str, int] = {}
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")
            for raw in messages:
                item = dict(raw)
                conversation_id = str(item.get("conversation_id") or "").strip()
                webspace_id = str(item.get("webspace_id") or "").strip()
                role = str(item.get("role") or "").strip()
                text = str(item.get("text") or "")
                if not conversation_id or not webspace_id or not role:
                    raise ValueError("conversation_id, webspace_id, and role are required")
                payload = dict(item.get("payload") or {})
                message_id = _normalize_id(payload.get("id"), "m")
                idempotency_key = str(item.get("idempotency_key") or "").strip() or None
                existing = None
                if idempotency_key:
                    existing = con.execute(
                        """
                        SELECT * FROM conversation_messages
                        WHERE conversation_id=? AND idempotency_key=?
                        """,
                        (conversation_id, idempotency_key),
                    ).fetchone()
                if existing is None:
                    existing = con.execute(
                        "SELECT * FROM conversation_messages WHERE message_id=?",
                        (message_id,),
                    ).fetchone()
                if existing is not None:
                    rows.append(existing)
                    continue
                if conversation_id not in next_seq:
                    maximum = con.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM conversation_messages WHERE conversation_id=?",
                        (conversation_id,),
                    ).fetchone()[0]
                    next_seq[conversation_id] = int(maximum or 0)
                next_seq[conversation_id] += 1
                seq = next_seq[conversation_id]
                now = float(item.get("ts") or time.time())
                thread_id = str(item.get("thread_id") or "").strip() or None
                channel_id = str(item.get("channel_id") or "").strip() or None
                owner = str(item.get("owner") or "").strip() or None
                actor_id = str(item.get("actor_id") or "").strip() or None
                actor_label = str(item.get("actor_label") or "").strip() or None
                actor_icon = str(item.get("actor_icon") or "").strip() or None
                route_id = str(item.get("route_id") or "").strip() or None
                request_id = str(item.get("request_id") or "").strip() or None
                turn_trace_id = str(item.get("turn_trace_id") or "").strip() or None
                retention_class = str(item.get("retention_class") or "normal").strip() or "normal"
                redaction_state = str(item.get("redaction_state") or "active").strip() or "active"
                con.execute(
                    """
                    INSERT INTO conversation_messages(
                        message_id, conversation_id, thread_id, seq, webspace_id, channel_id, owner,
                        actor_id, actor_label, actor_icon, role, text, route_id, ts,
                        request_id, turn_trace_id, idempotency_key, retention_class,
                        retention_until, redaction_state, redacted_at, redaction_reason,
                        payload_json, meta_json, created_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        message_id,
                        conversation_id,
                        thread_id,
                        seq,
                        webspace_id,
                        channel_id,
                        owner,
                        actor_id,
                        actor_label,
                        actor_icon,
                        role,
                        text,
                        route_id,
                        now,
                        request_id,
                        turn_trace_id,
                        idempotency_key,
                        retention_class,
                        item.get("retention_until"),
                        redaction_state,
                        item.get("redacted_at"),
                        str(item.get("redaction_reason") or "").strip() or None,
                        _json_dump(payload),
                        _json_dump(dict(item.get("meta") or {})),
                        now,
                    ),
                )
                _message_fts_upsert(
                    con,
                    message_id=message_id,
                    conversation_id=conversation_id,
                    thread_id=thread_id,
                    webspace_id=webspace_id,
                    channel_id=channel_id,
                    owner=owner,
                    role=role,
                    text=text,
                )
                inserted = con.execute(
                    "SELECT * FROM conversation_messages WHERE message_id=?",
                    (message_id,),
                ).fetchone()
                if inserted is not None:
                    rows.append(inserted)
            con.commit()
        except Exception:
            con.rollback()
            raise
    return [_row_to_message(row) for row in rows]


def update_message(
    message_id: str,
    *,
    text: str | None = None,
    payload: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Update one durable message in place while preserving its ledger sequence."""

    if not ensure_schema():
        raise RuntimeError("conversation store is unavailable")
    token = str(message_id or "").strip()
    if not token:
        raise ValueError("message_id is required")
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM conversation_messages WHERE message_id=?",
                (token,),
            ).fetchone()
            if row is None:
                raise KeyError(token)
            next_text = str(row["text"] if text is None else text)
            current_payload = _json_load(row["payload_json"], {})
            current_meta = _json_load(row["meta_json"], {})
            if payload is not None:
                current_payload.update(dict(payload))
            if meta is not None:
                current_meta.update(dict(meta))
            now = time.time()
            con.execute(
                """
                UPDATE conversation_messages
                SET text=?, payload_json=?, meta_json=?, ts=?
                WHERE message_id=?
                """,
                (next_text, _json_dump(current_payload), _json_dump(current_meta), now, token),
            )
            _message_fts_upsert(
                con,
                message_id=token,
                conversation_id=str(row["conversation_id"]),
                thread_id=str(row["thread_id"] or "") or None,
                webspace_id=str(row["webspace_id"]),
                channel_id=str(row["channel_id"]),
                owner=str(row["owner"]),
                role=str(row["role"]),
                text=next_text,
            )
            updated = con.execute(
                "SELECT * FROM conversation_messages WHERE message_id=?",
                (token,),
            ).fetchone()
            con.commit()
        except Exception:
            con.rollback()
            raise
    return _row_to_message(updated)


def get_message(message_id: str) -> dict[str, Any] | None:
    """Return one durable message by its stable ledger identity."""

    token = str(message_id or "").strip()
    if not token or not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM conversation_messages WHERE message_id=?",
            (token,),
        ).fetchone()
    return _row_to_message(row) if row is not None else None


def store_input_image(ref: str, content: bytes, *, now: float, retention: float, capacity: int) -> bool:
    """Keep immutable model-sized image bytes outside message payloads and transport logs."""
    if not ensure_schema():
        return False
    with _sql().connect() as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM conversation_images WHERE expires_at<=?", (now,))
        previous = con.execute("SELECT content FROM conversation_images WHERE ref=?", (ref,)).fetchone()
        if previous is not None:
            con.commit()
            return bytes(previous[0]) == content
        used = con.execute("SELECT COALESCE(SUM(length(content)),0) FROM conversation_images").fetchone()[0]
        if used + len(content) > capacity:
            con.commit()
            return False
        con.execute("INSERT INTO conversation_images VALUES (?,?,?)", (ref, content, now + retention))
        con.commit()
        return True


def input_image_context(source_id: str, *, webspace_id: str, conversation_id: str, now: float,
                        message_limit: int, image_limit: int, author_matches) -> list:
    """Read retained image bindings only from the addressed, active conversation and topic."""
    from adaos.services.conversation_images import ingress_attachments

    if not ensure_schema():
        return []
    with _sql().connect() as con:
        con.row_factory = sqlite3.Row
        source = con.execute(
            """SELECT meta_json, thread_id, owner, channel_id, seq FROM conversation_messages
               WHERE message_id=? AND webspace_id=? AND conversation_id=?
                 AND role='user' AND redaction_state='active'""",
            (source_id, webspace_id, conversation_id),
        ).fetchone()
        if source is None or not author_matches(_json_load(source["meta_json"], {})):
            return []
        rows = con.execute(
            """SELECT message_id, meta_json, idempotency_key, json_extract(payload_json,'$.attachments') AS attachments
               FROM conversation_messages WHERE conversation_id=? AND webspace_id=? AND thread_id IS ?
                 AND owner IS ? AND channel_id IS ? AND seq<=? AND seq>? AND role='user'
                 AND redaction_state='active' AND json_type(payload_json,'$.attachments')='array'
               ORDER BY seq DESC""",
            (conversation_id, webspace_id, source["thread_id"], source["owner"], source["channel_id"],
             source["seq"], source["seq"] - message_limit),
        ).fetchall()
        items = []
        for row in rows:
            if not author_matches(_json_load(row["meta_json"], {})):
                continue
            values = ingress_attachments(_json_load(row["attachments"], []), row["idempotency_key"])
            for value in values:
                stored = con.execute(
                    "SELECT content FROM conversation_images WHERE ref=? AND expires_at>?",
                    (value.get("ref"), now),
                ).fetchone() if value["status"] == "ready" else None
                items.append((row["message_id"], stored[0] if stored else None))
                if len(items) == image_limit:
                    return items
        return items


def owned_user_turn(message_id: str, *, webspace_id: str, channel_id: str, owner: str,
                    include_discussion: bool = False, discussion_source_allowed=None) -> dict[str, Any] | None:
    """Read one committed turn and at most six same-topic predecessors from ledger columns."""
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            """SELECT m.message_id AS source_message_id, m.conversation_id, m.thread_id, m.text, m.seq, m.meta_json, m.route_id
               FROM conversation_messages m JOIN conversation_conversations c USING (conversation_id)
               WHERE m.message_id=? AND m.webspace_id=? AND m.channel_id=? AND m.owner=?
                 AND c.owner=m.owner AND m.role='user' AND m.redaction_state='active'""",
            (message_id, webspace_id, channel_id, owner),
        ).fetchone()
        if row is None or not row["thread_id"]:
            return None
        history = con.execute(
            """SELECT message_id AS id, role, substr(text, 1, 768) AS text FROM conversation_messages
               WHERE conversation_id=? AND thread_id=? AND webspace_id=? AND owner=? AND channel_id=?
                 AND seq<? AND redaction_state='active' AND role IN ('user','hub','agent','assistant')
                 AND message_id NOT LIKE 'm.builder.accepted.%' ORDER BY seq DESC LIMIT 6""",
            (row["conversation_id"], row["thread_id"], webspace_id, owner, channel_id, row["seq"]),
        ).fetchall()
        discussion = None
        if include_discussion and callable(discussion_source_allowed) and str(row["thread_id"]).startswith("prompt-project:"):
            # The transcript remains in its owner. Supply a bounded migration/
            # recovery window of author evidence, not an unrestricted SQL or
            # history tool. Distinguish incomplete history from an empty draft.
            from adaos.services.builder.discussion import MAX_BYTES, MAX_SOURCES
            predecessors = con.execute(
                """SELECT message_id AS id, substr(text,1,4000) AS text, length(text)>4000 AS clipped, meta_json
                   FROM conversation_messages
                   WHERE conversation_id=? AND thread_id=? AND webspace_id=? AND owner=? AND channel_id=?
                     AND seq<? AND redaction_state='active' AND role='user'
                   ORDER BY seq DESC LIMIT ?""",
                (row["conversation_id"], row["thread_id"], webspace_id, owner, channel_id, row["seq"], MAX_SOURCES + 1),
            ).fetchall()
            discussion = {"complete": len(predecessors) <= MAX_SOURCES, "messages": []}
            for item in predecessors[:MAX_SOURCES]:
                if not discussion_source_allowed(_json_load(item["meta_json"], {})):
                    discussion["complete"] = False
                    continue
                candidate = {"id": item["id"], "text": item["text"] or ""}
                if item["clipped"]:
                    discussion["complete"] = False
                discussion["messages"].insert(0, candidate)
                if len(json.dumps(discussion, ensure_ascii=False).encode()) > MAX_BYTES:
                    discussion["messages"].pop(0)
                    discussion["complete"] = False
                    break
    topic = {"conversation_id": row["conversation_id"], "thread_id": row["thread_id"]}
    messages = [dict(item) for item in reversed(history)]
    messages.append({"id": message_id, "role": "user"})
    resolution = _json_load(row["meta_json"], {}).get("builder_route_resolution") if channel_id == "builder" else None
    return {**topic, "source_message_id": message_id, "text": row["text"], "ingress_route_id": row["route_id"],
            "conversation_context": {**topic, "messages": messages},
            **({"route_resolution": resolution} if resolution in ("registry_busy", "selected_project_unavailable") else {}),
            **({"discussion_context": discussion} if discussion is not None else {})}


def read_topic_action_outcomes(message_id: str, *, conversation_id: str, thread_id: str,
                             webspace_id: str, channel_id: str, owner: str, actor_id: str,
                             user_ref: str, focus_ref: str, include_dispatch_identity: bool = False) -> list[dict[str, Any]]:
    """Observe three earlier, admitted choices for the participant in this exact topic."""
    if not ensure_schema():
        return []
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            """SELECT d.status, d.response_id, d.updated_at AS dispatch_updated_at,
                      json_extract(r.payload_json, '$.consumed_command.value') AS operation,
                      CASE WHEN json_extract(r.payload_json, '$.consumed_command.command')='plan_prototype_change'
                                AND json_type(d.payload_json, '$.outcome.prototype_dispatch')='object'
                           THEN 'builder.prototype.edit' END AS execution_operation,
                      CASE WHEN json_extract(r.payload_json, '$.consumed_command.value')='builder.prototype.edit'
                           THEN json_extract(i.payload_json, '$.metadata.decision_context.change_ref')
                           WHEN json_extract(r.payload_json, '$.consumed_command.command')='plan_prototype_change'
                           THEN json_extract(d.payload_json, '$.outcome.prototype_dispatch.change_ref') END AS change_ref,
                      CASE WHEN json_extract(r.payload_json, '$.consumed_command.value')='builder.prototype.edit'
                           THEN COALESCE(json_extract(i.payload_json, '$.metadata.decision_context.prototype_revision'),
                                         json_extract(d.payload_json, '$.outcome.base_revision'))
                           WHEN json_extract(r.payload_json, '$.consumed_command.command')='plan_prototype_change'
                           THEN json_extract(d.payload_json, '$.outcome.prototype_dispatch.base_revision') END AS base_revision,
                      json_extract(d.payload_json, '$.outcome.receipt_ref') AS receipt_ref,
                      json_extract(d.payload_json, '$.outcome.attempt_id') AS attempt_id,
                      json_extract(d.payload_json, '$.outcome.reason_code') AS reason_code,
                      CASE WHEN d.status='input_required' THEN json_extract(d.payload_json, '$.outcome.requested_input') END
                        AS requested_input
                 FROM conversation_messages m
                 JOIN conversation_interactions i ON i.conversation_id=m.conversation_id AND i.owner=m.owner
                 JOIN conversation_interaction_responses r ON r.interaction_id=i.interaction_id AND r.actor_id=?
                 JOIN conversation_interaction_dispatches d ON d.response_id=r.response_id
                 JOIN conversation_messages origin ON origin.message_id=json_extract(i.payload_json, '$.metadata.decision_context.source_message_id')
                WHERE m.message_id=? AND m.conversation_id=? AND m.thread_id=? AND m.webspace_id=?
                  AND m.channel_id=? AND m.owner=? AND m.role='user' AND m.redaction_state='active'
                  AND origin.conversation_id=m.conversation_id AND origin.webspace_id=m.webspace_id
                  AND origin.thread_id=i.thread_id AND origin.channel_id=m.channel_id AND origin.owner=m.owner
                  AND origin.redaction_state='active' AND origin.seq<m.seq
                  AND (i.thread_id=m.thread_id OR (d.status='succeeded' AND
                       json_extract(d.payload_json, '$.outcome.destination_thread_id')=m.thread_id))
                  AND json_extract(i.payload_json, '$.metadata.decision_context.user_ref')=?
                  AND json_extract(i.payload_json, '$.metadata.decision_context.focus_ref')=?
                  AND json_extract(i.payload_json, '$.metadata.latest_response_id')=r.response_id
                  AND json_extract(i.payload_json, '$.metadata.proposal_digest') IS NOT NULL
                  AND json_extract(r.payload_json, '$.assurance_receipt.admitted')=1
                  AND julianday(r.created_at)<=julianday(m.created_at, 'unixepoch')
                ORDER BY r.created_at DESC, r.rowid DESC LIMIT 3""",
            (actor_id, message_id, conversation_id, thread_id, webspace_id, channel_id, owner, user_ref, focus_ref),
        ).fetchall()
    return [{key: value for key, value in dict(row).items()
             if (include_dispatch_identity or key not in {"response_id", "dispatch_updated_at"})
             and isinstance(value, str) and 0 < len(value) <= (1000 if key == "requested_input" else 240)}
            for row in rows if isinstance(row["operation"], str)]


def read_latest_topic_semantic_decision(message_id: str, *, conversation_id: str, thread_id: str, webspace_id: str,
                                        channel_id: str, message_owner: str, decision_owner: str, actor_id: str,
                                        exact_text: str) -> dict[str, Any] | None:
    """Observe one last causal choice in an exact, verified participant topic.

    Do not look past a newer choice with a different meaning. A named origin
    counts only if it is an earlier active user turn in the same topic.
    Router stamps verified_user_ref from the invocation, after removing an
    untrusted marker. The message's actor_id is display routing, not that proof.
    """
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            """SELECT i.payload_json AS interaction, r.payload_json AS response, d.payload_json AS dispatch,
                      origin.message_id AS origin_message_id, m.created_at AS reply_epoch
                 FROM conversation_messages m
                 JOIN conversation_interactions i ON i.conversation_id=m.conversation_id
                       AND COALESCE(i.thread_id, json_extract(i.payload_json, '$.metadata.thread_id'))=m.thread_id
                 JOIN conversation_interaction_responses r ON r.interaction_id=i.interaction_id
                       AND r.actor_id=json_extract(m.meta_json, '$.verified_user_ref')
                 LEFT JOIN conversation_interaction_dispatches d ON d.response_id=r.response_id
                 LEFT JOIN conversation_messages origin ON origin.message_id=COALESCE(
                       json_extract(i.payload_json, '$.metadata.copy_origin_message_id'),
                       json_extract(i.payload_json, '$.metadata.order_origin_message_id'))
                       AND origin.conversation_id=m.conversation_id AND origin.thread_id=m.thread_id
                       AND origin.webspace_id=m.webspace_id AND origin.channel_id=m.channel_id
                       AND origin.owner=m.owner AND origin.route_id='voice_chat' AND origin.role='user'
                       AND json_extract(origin.meta_json, '$.verified_user_ref')=r.actor_id
                       AND origin.redaction_state='active' AND origin.seq<m.seq
                WHERE m.message_id=? AND m.conversation_id=? AND m.thread_id=? AND m.webspace_id=?
                  AND m.channel_id=? AND m.owner=? AND json_extract(m.meta_json, '$.verified_user_ref')=?
                  AND m.text=? AND m.route_id='voice_chat' AND m.role='user' AND m.redaction_state='active'
                  AND i.owner=? AND json_extract(i.payload_json, '$.metadata.reply_webspace_id')=m.webspace_id
                  AND json_extract(i.payload_json, '$.metadata.latest_response_id')=r.response_id
                  AND json_extract(r.payload_json, '$.assurance_receipt.admitted')=1
                  AND julianday(r.created_at)<=julianday(m.created_at, 'unixepoch')
                ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1""",
            (message_id, conversation_id, thread_id, webspace_id, channel_id, message_owner, actor_id, exact_text, decision_owner),
        ).fetchone()
    if row is None:
        return None
    return {**{key: _json_load(row[key], {}) for key in ('interaction', 'response', 'dispatch')},
            'origin_message_id': row['origin_message_id'], 'reply_epoch': row['reply_epoch']}


def last_confirmed_topic(*, conversation_id: str, webspace_id: str, owner: str,
                         actor_id: str, user_ref: str, focus_ref: str) -> dict[str, str] | None:
    """Restore the latest admitted selection for this exact participant, even after restart."""
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            """SELECT i.thread_id AS source_thread_id,
                      json_extract(d.payload_json, '$.outcome.destination_thread_id') AS thread_id,
                      json_extract(d.payload_json, '$.outcome.selected_project_ref') AS project_ref
                 FROM conversation_interaction_responses r
                 JOIN conversation_interactions i USING(interaction_id)
                 JOIN conversation_interaction_dispatches d USING(response_id)
                WHERE r.actor_id=? AND i.owner=? AND i.conversation_id=? AND d.status='succeeded'
                  AND json_extract(i.payload_json, '$.metadata.decision_context.source_webspace_id')=?
                  AND json_extract(i.payload_json, '$.metadata.decision_context.user_ref')=?
                  AND json_extract(i.payload_json, '$.metadata.decision_context.focus_ref')=?
                  AND json_extract(i.payload_json, '$.metadata.latest_response_id')=r.response_id
                  AND json_extract(r.payload_json, '$.assurance_receipt.admitted')=1
                  AND json_extract(i.payload_json, '$.metadata.proposal_digest') IS NOT NULL
                  AND json_type(d.payload_json, '$.outcome.destination_thread_id')='text'
                ORDER BY r.created_at DESC, r.rowid DESC LIMIT 1""",
            (actor_id, owner, conversation_id, webspace_id, user_ref, focus_ref),
        ).fetchone()
    return dict(row) if row else None


def confirm_message(message_id: str, *, conversation_id: str, thread_id: str,
                    webspace_id: str, channel_id: str, owner: str, role: str,
                    text: str) -> bool:
    """Verify committed ingress against authoritative columns, no payload read."""
    if not ensure_schema():
        return False
    with _sql().connect() as con:  # type: ignore[union-attr]
        row=con.execute("""SELECT message_id FROM conversation_messages
            WHERE message_id=? AND conversation_id=? AND COALESCE(thread_id,'')=?
              AND webspace_id=? AND channel_id=? AND owner=? AND role=? AND text=?
              AND redaction_state='active'""",
            (message_id,conversation_id,thread_id or '',webspace_id,channel_id,owner,role,text)).fetchone()
    return row is not None


def upsert_job_message(
    *,
    job_id: str,
    phase: str,
    terminal: bool,
    conversation_id: str,
    thread_id: str | None = None,
    webspace_id: str,
    channel_id: str,
    owner: str,
    role: str,
    text: str,
    payload: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    actor_icon: str | None = None,
    route_id: str | None = None,
    request_id: str | None = None,
    turn_trace_id: str | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    """Materialize accepted/progress/terminal phases into one stable message."""

    job = str(job_id or "").strip()
    if not job:
        raise ValueError("job_id is required")
    phase_token = str(phase or "").strip() or "unknown"
    idem = f"conversation.job:{job}"
    message = append_message(
        conversation_id=conversation_id,
        thread_id=thread_id,
        webspace_id=webspace_id,
        channel_id=channel_id,
        owner=owner,
        role=role,
        text=text,
        payload={
            **dict(payload or {}),
            "job_id": job,
            "job_phase": phase_token,
            "job_terminal": bool(terminal),
        },
        meta={**dict(meta or {}), "message_update_mode": "job_stable"},
        actor_id=actor_id,
        actor_label=actor_label,
        actor_icon=actor_icon,
        route_id=route_id,
        request_id=request_id,
        turn_trace_id=turn_trace_id,
        idempotency_key=idem,
        ts=ts,
    )
    if message is None:
        raise RuntimeError("conversation store is unavailable")
    if str(message.get("job_phase") or "") == phase_token and str(message.get("text") or "") == text:
        return message
    return update_message(
        str(message["id"]),
        text=text,
        payload={
            **dict(payload or {}),
            "job_id": job,
            "job_phase": phase_token,
            "job_terminal": bool(terminal),
        },
        meta={**dict(meta or {}), "message_update_mode": "job_stable"},
    )


def materialize_message(
    *,
    conversation_id: str,
    thread_id: str | None = None,
    webspace_id: str,
    channel_id: str,
    owner: str,
    role: str,
    text: str,
    payload: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    actor_id: str | None = None,
    actor_label: str | None = None,
    actor_icon: str | None = None,
    route_id: str | None = None,
    request_id: str | None = None,
    turn_trace_id: str | None = None,
    idempotency_key: str | None = None,
    ts: float | None = None,
) -> dict[str, Any] | None:
    """Persist an ordinary message or update one stable async-job card.

    ``progress_group_id`` is transport-neutral: browser, Voice, Telegram, and
    API relays all converge on the same durable message contract.  A delivery
    replay can update the card but cannot create another transcript entry or
    repeat the underlying job.
    """

    body = dict(payload or {})
    metadata = dict(meta or {})
    job_id = str(
        metadata.get("progress_group_id")
        or body.get("progress_group_id")
        or body.get("job_id")
        or ""
    ).strip()
    if not job_id:
        return append_message(
            conversation_id=conversation_id,
            thread_id=thread_id,
            webspace_id=webspace_id,
            channel_id=channel_id,
            owner=owner,
            role=role,
            text=text,
            payload=body,
            meta=metadata,
            actor_id=actor_id,
            actor_label=actor_label,
            actor_icon=actor_icon,
            route_id=route_id,
            request_id=request_id,
            turn_trace_id=turn_trace_id,
            idempotency_key=idempotency_key,
            ts=ts,
        )
    phase = str(
        metadata.get("progress_phase")
        or metadata.get("progress_status")
        or body.get("job_phase")
        or "progress"
    ).strip().lower()
    terminal = bool(body.get("job_terminal")) or phase in {
        "completed",
        "failed",
        "cancelled",
        "canceled",
        "expired",
        "rejected",
    }
    return upsert_job_message(
        job_id=job_id,
        phase=phase,
        terminal=terminal,
        conversation_id=conversation_id,
        thread_id=thread_id,
        webspace_id=webspace_id,
        channel_id=channel_id,
        owner=owner,
        role=role,
        text=text,
        payload=body,
        meta=metadata,
        actor_id=actor_id,
        actor_label=actor_label,
        actor_icon=actor_icon,
        route_id=route_id,
        request_id=request_id,
        turn_trace_id=turn_trace_id,
        ts=ts,
    )


def list_projection(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    active_agent_id: str | None = None,
    before_cursor: Any = None,
    limit: int = 8,
    max_items: int = 200,
) -> dict[str, Any]:
    if not ensure_schema():
        return {
            "messages": [],
            "has_more_before": False,
            "before_cursor": "",
            "total_message_count": 0,
        }
    safe_limit = max(1, min(int(limit or 8), 64))
    safe_max = max(safe_limit, min(int(max_items or 200), 500))
    cursor: int | None = None
    try:
        cursor = int(str(before_cursor or "").strip()) if str(before_cursor or "").strip() else None
    except Exception:
        cursor = None
    thread_filter = str(thread_id or "").strip()
    where = "conversation_id=?"
    params_base: list[Any] = [conversation_id]
    if thread_filter:
        where += " AND thread_id=?"
        params_base.append(thread_filter)
    agent_filter = str(active_agent_id or "").strip()
    if agent_filter:
        # Conversational agents intentionally share one durable conversation.
        # Keep their browser projections independent by selecting the agent
        # recorded either as the actor or in the canonical message envelope.
        where += """
            AND (
                actor_id=?
                OR (json_valid(payload_json) AND json_extract(payload_json, '$.active_agent_id')=?)
                OR (json_valid(meta_json) AND json_extract(meta_json, '$.active_agent_id')=?)
            )
        """
        params_base.extend([agent_filter, agent_filter, agent_filter])
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        total = int(
            con.execute(
                f"SELECT COUNT(*) FROM conversation_messages WHERE {where}",
                params_base,
            ).fetchone()[0]
            or 0
        )
        if cursor and cursor >= 1:
            older = con.execute(
                """
                SELECT seq FROM conversation_messages
                WHERE {where} AND seq <= ?
                ORDER BY seq DESC
                LIMIT ?
                """.format(where=where),
                [*params_base, cursor, safe_limit],
            ).fetchall()
            start_seq = min((int(row["seq"]) for row in older), default=cursor)
            rows = con.execute(
                """
                SELECT *
                FROM conversation_messages
                WHERE {where} AND seq >= ?
                ORDER BY seq ASC
                LIMIT ?
                """.format(where=where),
                [*params_base, start_seq, safe_max],
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT *
                FROM conversation_messages
                WHERE {where}
                ORDER BY seq DESC
                LIMIT ?
                """.format(where=where),
                [*params_base, safe_limit],
            ).fetchall()
            rows = list(reversed(rows))
    messages = [_row_to_message(row) for row in rows]
    min_seq = min((int(item.get("seq") or 0) for item in messages), default=0)
    return {
        "messages": messages,
        "has_more_before": bool(min_seq > 1),
        "before_cursor": str(max(0, min_seq - 1)) if messages else "",
        "total_message_count": total,
    }


def list_webspace_projection(
    webspace_id: str,
    *,
    before_cursor: Any = None,
    limit: int = 8,
    max_items: int = 200,
    hub_lifecycle_conversation: str | None = None,
) -> dict[str, Any]:
    """Return the canonical cross-agent dialog timeline for one webspace.

    Individual agent feeds remain projections of their shared conversation.
    General is a read-model over all dialog conversations, ordered by message
    time rather than per-conversation sequence numbers.
    """

    if not ensure_schema():
        return {
            "messages": [],
            "has_more_before": False,
            "before_cursor": "",
            "total_message_count": 0,
            "feed_scope": "all",
        }
    ws = str(webspace_id or "").strip() or "default"
    safe_limit = max(1, min(int(limit or 8), 64))
    safe_max = max(safe_limit, min(int(max_items or 200), 500))
    cursor: float | None = None
    try:
        cursor = float(str(before_cursor or "").strip()) if str(before_cursor or "").strip() else None
    except Exception:
        cursor = None
    feed_where = "webspace_id=? AND COALESCE(channel_id, '') <> '' AND COALESCE(route_id, 'voice_chat')='voice_chat'"
    feed_params: list[Any] = [ws]
    if hub_lifecycle_conversation:
        feed_where = f"(({feed_where}) OR (conversation_id=? AND role='system' AND route_id='hub.lifecycle'))"
        feed_params.append(hub_lifecycle_conversation)
    where = feed_where
    params = list(feed_params)
    if cursor is not None:
        where += " AND ts < ?"
        params.append(cursor)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        total = int(
            con.execute(
                f"""
                SELECT COUNT(*) FROM conversation_messages
                WHERE {feed_where}
                """,
                feed_params,
            ).fetchone()[0]
            or 0
        )
        rows = con.execute(
            f"""
            SELECT * FROM conversation_messages
            WHERE {where}
            ORDER BY ts DESC, created_at DESC, message_id DESC
            LIMIT ?
            """,
            [*params, safe_max if cursor is not None else safe_limit],
        ).fetchall()
    rows = list(reversed(rows))
    messages = [_row_to_message(row) for row in rows]
    oldest_ts = min((float(item.get("ts") or 0.0) for item in messages), default=0.0)
    visible_before = 0
    if oldest_ts > 0:
        with _sql().connect() as con:  # type: ignore[union-attr]
            visible_before = int(
                con.execute(
                    f"""
                    SELECT COUNT(*) FROM conversation_messages
                    WHERE {feed_where} AND ts < ?
                    """,
                    [*feed_params, oldest_ts],
                ).fetchone()[0]
                or 0
            )
    return {
        "messages": messages,
        "has_more_before": visible_before > 0,
        "before_cursor": format(oldest_ts, ".9f") if messages and visible_before > 0 else "",
        "total_message_count": total,
        "feed_scope": "all",
    }


def recover_projection_from_store(
    current_projection: Mapping[str, Any] | None,
    *,
    conversation_id: str,
    thread_id: str | None = None,
    active_agent_id: str | None = None,
    limit: int = 8,
    max_items: int = 200,
) -> dict[str, Any]:
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id is required")
    current = dict(current_projection or {}) if isinstance(current_projection, Mapping) else {}
    store_projection = list_projection(
        cid,
        thread_id=thread_id,
        active_agent_id=active_agent_id,
        limit=limit,
        max_items=max_items,
    )
    store_messages = [dict(item) for item in store_projection.get("messages") or [] if isinstance(item, Mapping)]
    current_messages = [dict(item) for item in current.get("messages") or [] if isinstance(item, Mapping)]
    reason = _projection_recovery_reason(
        current=current,
        current_messages=current_messages,
        store=store_projection,
        store_messages=store_messages,
        conversation_id=cid,
        thread_id=str(thread_id or "").strip() or None,
    )
    if reason and store_messages:
        recovered = dict(store_projection)
        recovered["conversation_id"] = cid
        if thread_id:
            recovered["thread_id"] = str(thread_id).strip()
        recovered["recovery"] = {
            "schema": "adaos.conversation.projection_recovery.v1",
            "recovered": True,
            "reason": reason,
            "source": "node_store",
            "previous_message_count": len(current_messages),
            "previous_total_message_count": _projection_int(current.get("total_message_count"), len(current_messages)),
            "store_total_message_count": _projection_int(store_projection.get("total_message_count"), len(store_messages)),
        }
        return recovered
    selected = dict(current) if current_messages else dict(store_projection)
    selected["conversation_id"] = cid
    if thread_id:
        selected["thread_id"] = str(thread_id).strip()
    selected.setdefault("messages", current_messages if current_messages else store_messages)
    selected.setdefault("has_more_before", bool(store_projection.get("has_more_before")))
    selected.setdefault("before_cursor", str(store_projection.get("before_cursor") or ""))
    selected.setdefault("total_message_count", _projection_int(store_projection.get("total_message_count"), len(selected["messages"])))
    selected["recovery"] = {
        "schema": "adaos.conversation.projection_recovery.v1",
        "recovered": False,
        "reason": "current_projection_usable" if current_messages else "store_projection_empty",
        "source": "current_projection" if current_messages else "node_store",
        "store_total_message_count": _projection_int(store_projection.get("total_message_count"), len(store_messages)),
    }
    return selected


def _projection_recovery_reason(
    *,
    current: Mapping[str, Any],
    current_messages: list[dict[str, Any]],
    store: Mapping[str, Any],
    store_messages: list[dict[str, Any]],
    conversation_id: str,
    thread_id: str | None,
) -> str:
    if not store_messages:
        return ""
    current_conversation_id = str(current.get("conversation_id") or "").strip()
    if current_conversation_id and current_conversation_id != conversation_id:
        return "conversation_mismatch"
    current_thread_id = str(current.get("thread_id") or current.get("conversation_topic_id") or "").strip()
    if thread_id and current_thread_id and current_thread_id != thread_id:
        return "thread_mismatch"
    if not current_messages:
        return "empty_projection"
    current_total = _projection_int(current.get("total_message_count"), len(current_messages))
    store_total = _projection_int(store.get("total_message_count"), len(store_messages))
    if store_total > current_total:
        return "stale_total"
    if _projection_tail_seq(store_messages) > _projection_tail_seq(current_messages):
        return "stale_tail"
    if _projection_tail_signature(store_messages) != _projection_tail_signature(current_messages):
        return "tail_mismatch"
    return ""


def _projection_tail_seq(messages: list[dict[str, Any]]) -> int:
    return max((_projection_int(item.get("seq"), 0) for item in messages), default=0)


def _projection_tail_signature(messages: list[dict[str, Any]]) -> tuple[tuple[int, str, str, str], ...]:
    tail = messages[-min(len(messages), 16) :]
    return tuple(
        (
            _projection_int(item.get("seq"), 0),
            str(item.get("id") or ""),
            str(item.get("from") or item.get("role") or ""),
            str(item.get("text") or ""),
        )
        for item in tail
    )


def _projection_int(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return int(fallback or 0)


def list_messages(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    limit: int = 500,
    ascending: bool = True,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    safe_limit = max(1, min(int(limit or 500), 5000))
    thread_filter = str(thread_id or "").strip()
    where = "conversation_id=?"
    params: list[Any] = [conversation_id]
    if thread_filter:
        where += " AND thread_id=?"
        params.append(thread_filter)
    order = "ASC" if ascending else "DESC"
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_messages
            WHERE {where}
            ORDER BY seq {order}
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
    return [_row_to_message(row) for row in rows]


def search_messages(
    query: str,
    *,
    conversation_id: str | None = None,
    thread_id: str | None = None,
    owner: str | None = None,
    channel_id: str | None = None,
    limit: int = 50,
    include_redacted: bool = False,
) -> list[dict[str, Any]]:
    token = str(query or "").strip()
    if not token or not ensure_schema():
        return []
    safe_limit = max(1, min(int(limit or 50), 200))
    filters: list[str] = []
    params: list[Any] = []
    if conversation_id:
        filters.append("m.conversation_id=?")
        params.append(conversation_id)
    if thread_id:
        filters.append("m.thread_id=?")
        params.append(thread_id)
    if owner:
        filters.append("m.owner=?")
        params.append(owner)
    if channel_id:
        filters.append("m.channel_id=?")
        params.append(channel_id)
    if not include_redacted:
        filters.append("m.redaction_state!='redacted'")
    filter_sql = f"AND {' AND '.join(filters)}" if filters else ""
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        if _ensure_fts(con):
            try:
                rows = con.execute(
                    f"""
                    SELECT m.*, bm25(conversation_messages_fts) AS search_rank
                    FROM conversation_messages_fts
                    JOIN conversation_messages m ON m.message_id=conversation_messages_fts.message_id
                    WHERE conversation_messages_fts MATCH ? {filter_sql}
                    ORDER BY search_rank ASC, m.ts DESC
                    LIMIT ?
                    """,
                    [_fts_query(token), *params, safe_limit],
                ).fetchall()
                results = [_row_to_message(row) for row in rows]
                for index, item in enumerate(results):
                    item["search"] = {"backend": "fts", "rank": float(rows[index]["search_rank"] or 0.0)}
                return results
            except sqlite3.Error:
                pass
        like_filters = ["m.text LIKE ?"]
        like_params: list[Any] = [f"%{token}%"]
        if conversation_id:
            like_filters.append("m.conversation_id=?")
            like_params.append(conversation_id)
        if thread_id:
            like_filters.append("m.thread_id=?")
            like_params.append(thread_id)
        if owner:
            like_filters.append("m.owner=?")
            like_params.append(owner)
        if channel_id:
            like_filters.append("m.channel_id=?")
            like_params.append(channel_id)
        if not include_redacted:
            like_filters.append("m.redaction_state!='redacted'")
        rows = con.execute(
            f"""
            SELECT m.*
            FROM conversation_messages m
            WHERE {' AND '.join(like_filters)}
            ORDER BY m.ts DESC
            LIMIT ?
            """,
            [*like_params, safe_limit],
        ).fetchall()
    results = [_row_to_message(row) for row in rows]
    for item in results:
        item["search"] = {"backend": "like", "rank": None}
    return results


def rebuild_conversation_segments(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    segment_size: int = 40,
) -> dict[str, Any]:
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id is required")
    if not ensure_schema():
        return {"schema": "adaos.conversation.segment_rebuild.v1", "ok": False, "status": "unavailable"}
    clean_thread = str(thread_id or "").strip() or None
    safe_size = max(2, min(int(segment_size or 40), 200))
    where = "conversation_id=? AND redaction_state!='redacted'"
    params: list[Any] = [cid]
    if clean_thread is not None:
        where += " AND thread_id=?"
        params.append(clean_thread)
    now = time.time()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_messages
            WHERE {where}
            ORDER BY seq ASC
            """,
            params,
        ).fetchall()
        if clean_thread is None:
            con.execute("DELETE FROM conversation_segments WHERE conversation_id=? AND thread_id IS NULL", (cid,))
            if _ensure_fts(con):
                con.execute("DELETE FROM conversation_segments_fts WHERE conversation_id=? AND thread_id IS NULL", (cid,))
        else:
            con.execute("DELETE FROM conversation_segments WHERE conversation_id=? AND thread_id=?", (cid, clean_thread))
            if _ensure_fts(con):
                con.execute("DELETE FROM conversation_segments_fts WHERE conversation_id=? AND thread_id=?", (cid, clean_thread))
        count = 0
        for index in range(0, len(rows), safe_size):
            chunk = rows[index : index + safe_size]
            if not chunk:
                continue
            messages = [_row_to_message(row) for row in chunk]
            start_seq = int(messages[0].get("seq") or 0)
            end_seq = int(messages[-1].get("seq") or 0)
            segment_id = f"seg.{cid}.{clean_thread or 'root'}.{start_seq}.{end_seq}"
            summary = _segment_summary_text(messages)
            refs = [
                {
                    "type": "conversation_message",
                    "conversation_id": cid,
                    "message_id": str(item.get("id") or ""),
                    "seq": int(item.get("seq") or 0),
                }
                for item in messages
            ]
            retention_class = "ephemeral" if any(str(item.get("retention_class") or "") == "ephemeral" for item in messages) else "normal"
            con.execute(
                """
                INSERT INTO conversation_segments(
                    segment_id, conversation_id, thread_id, start_seq, end_seq,
                    message_count, summary, source_refs_json, retention_class,
                    redaction_state, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    segment_id,
                    cid,
                    clean_thread,
                    start_seq,
                    end_seq,
                    len(messages),
                    summary,
                    _json_dump(refs),
                    retention_class,
                    "active",
                    now,
                    now,
                ),
            )
            _segment_fts_upsert(
                con,
                segment_id=segment_id,
                conversation_id=cid,
                thread_id=clean_thread,
                summary=summary,
            )
            count += 1
        con.commit()
    return {
        "schema": "adaos.conversation.segment_rebuild.v1",
        "ok": True,
        "status": "rebuilt",
        "conversation_id": cid,
        "thread_id": clean_thread,
        "segment_size": safe_size,
        "message_count": len(rows),
        "segment_count": count,
    }


def compact_conversation_history(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    keep_last_messages: int = 40,
    segment_size: int = 40,
) -> dict[str, Any]:
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id is required")
    if not ensure_schema():
        return {"schema": "adaos.conversation.summary_compaction.v1", "ok": False, "status": "unavailable"}
    clean_thread = str(thread_id or "").strip() or None
    safe_keep = max(0, min(int(keep_last_messages or 0), 5000))
    safe_size = max(2, min(int(segment_size or 40), 200))
    where = ["conversation_id=?", "redaction_state!='redacted'"]
    params: list[Any] = [cid]
    if clean_thread is not None:
        where.append("thread_id=?")
        params.append(clean_thread)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        message_rows = con.execute(
            f"""
            SELECT message_id, seq
            FROM conversation_messages
            WHERE {' AND '.join(where)}
            ORDER BY seq ASC
            """,
            params,
        ).fetchall()
    message_count = len(message_rows)
    if message_count == 0:
        return {
            "schema": "adaos.conversation.summary_compaction.v1",
            "ok": True,
            "status": "empty",
            "conversation_id": cid,
            "thread_id": clean_thread,
            "message_count": 0,
            "segment_count": 0,
            "compacted_message_count": 0,
            "raw_tail_count": 0,
            "summary_refs": [],
            "raw_tail_refs": [],
        }
    if message_count <= safe_keep:
        tail_refs = [_message_range_ref(cid, row) for row in message_rows]
        return {
            "schema": "adaos.conversation.summary_compaction.v1",
            "ok": True,
            "status": "up_to_date",
            "conversation_id": cid,
            "thread_id": clean_thread,
            "message_count": message_count,
            "segment_count": 0,
            "compacted_message_count": 0,
            "raw_tail_count": len(tail_refs),
            "summary_refs": [],
            "raw_tail_refs": tail_refs,
        }

    tail_rows = message_rows[-safe_keep:] if safe_keep else []
    tail_start_seq = int(tail_rows[0]["seq"]) if tail_rows else int(message_rows[-1]["seq"]) + 1
    rebuild = rebuild_conversation_segments(cid, thread_id=clean_thread, segment_size=safe_size)
    if not rebuild.get("ok"):
        return {
            "schema": "adaos.conversation.summary_compaction.v1",
            "ok": False,
            "status": str(rebuild.get("status") or "segment_rebuild_failed"),
            "conversation_id": cid,
            "thread_id": clean_thread,
            "rebuild": rebuild,
        }
    segments = sorted(
        (
            item
            for item in list_conversation_segments(cid, thread_id=clean_thread, limit=5000)
            if int(item.get("start_seq") or 0) < tail_start_seq
        ),
        key=lambda item: int(item.get("start_seq") or 0),
    )
    summary_refs = [
        {
            "type": "conversation_segment",
            "segment_id": str(item.get("id") or item.get("segment_id") or ""),
            "conversation_id": cid,
            "thread_id": item.get("thread_id"),
            "start_seq": int(item.get("start_seq") or 0),
            "end_seq": int(item.get("end_seq") or 0),
            "message_count": int(item.get("message_count") or 0),
            "source_refs": list(item.get("source_refs") or []),
        }
        for item in segments
    ]
    tail_refs = [_message_range_ref(cid, row) for row in tail_rows]
    compacted_message_count = len([row for row in message_rows if int(row["seq"]) < tail_start_seq])
    return {
        "schema": "adaos.conversation.summary_compaction.v1",
        "ok": True,
        "status": "compacted",
        "conversation_id": cid,
        "thread_id": clean_thread,
        "message_count": message_count,
        "segment_count": len(summary_refs),
        "compacted_message_count": compacted_message_count,
        "raw_tail_count": len(tail_refs),
        "tail_start_seq": tail_start_seq,
        "summary_refs": summary_refs,
        "raw_tail_refs": tail_refs,
        "rebuild": rebuild,
    }


def _message_range_ref(conversation_id: str, row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    return {
        "type": "conversation_message",
        "conversation_id": conversation_id,
        "message_id": str(_row_value(row, "message_id") or _row_value(row, "id") or ""),
        "seq": int(_row_value(row, "seq") or 0),
    }


def list_conversation_segments(
    conversation_id: str,
    *,
    thread_id: str | None = None,
    limit: int = 20,
    include_redacted: bool = False,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    clean_thread = str(thread_id or "").strip()
    where = ["conversation_id=?"]
    params: list[Any] = [conversation_id]
    if clean_thread:
        where.append("thread_id=?")
        params.append(clean_thread)
    if not include_redacted:
        where.append("redaction_state!='redacted'")
    safe_limit = max(1, min(int(limit or 20), 200))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_segments
            WHERE {' AND '.join(where)}
            ORDER BY end_seq DESC
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
    return [_row_to_segment(row) for row in rows]


def search_conversation_segments(
    query: str,
    *,
    conversation_id: str | None = None,
    thread_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    token = str(query or "").strip()
    if not token or not ensure_schema():
        return []
    safe_limit = max(1, min(int(limit or 20), 200))
    filters: list[str] = ["s.redaction_state!='redacted'"]
    params: list[Any] = []
    if conversation_id:
        filters.append("s.conversation_id=?")
        params.append(conversation_id)
    if thread_id:
        filters.append("s.thread_id=?")
        params.append(thread_id)
    filter_sql = f"AND {' AND '.join(filters)}" if filters else ""
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        if _ensure_fts(con):
            try:
                rows = con.execute(
                    f"""
                    SELECT s.*, bm25(conversation_segments_fts) AS search_rank
                    FROM conversation_segments_fts
                    JOIN conversation_segments s ON s.segment_id=conversation_segments_fts.segment_id
                    WHERE conversation_segments_fts MATCH ? {filter_sql}
                    ORDER BY search_rank ASC, s.end_seq DESC
                    LIMIT ?
                    """,
                    [_fts_query(token), *params, safe_limit],
                ).fetchall()
                results = [_row_to_segment(row) for row in rows]
                for index, item in enumerate(results):
                    item["search"] = {"backend": "fts", "rank": float(rows[index]["search_rank"] or 0.0)}
                return results
            except sqlite3.Error:
                pass
        like_filters = ["summary LIKE ?", "redaction_state!='redacted'"]
        like_params: list[Any] = [f"%{token}%"]
        if conversation_id:
            like_filters.append("conversation_id=?")
            like_params.append(conversation_id)
        if thread_id:
            like_filters.append("thread_id=?")
            like_params.append(thread_id)
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_segments
            WHERE {' AND '.join(like_filters)}
            ORDER BY end_seq DESC
            LIMIT ?
            """,
            [*like_params, safe_limit],
        ).fetchall()
    results = [_row_to_segment(row) for row in rows]
    for item in results:
        item["search"] = {"backend": "like", "rank": None}
    return results


def segment_summary_health(conversation_id: str, *, thread_id: str | None = None) -> dict[str, Any]:
    if not ensure_schema():
        return {"schema": "adaos.conversation.segment_summary_health.v1", "status": "unavailable"}
    clean_thread = str(thread_id or "").strip()
    msg_where = ["conversation_id=?", "redaction_state!='redacted'"]
    msg_params: list[Any] = [conversation_id]
    seg_where = ["conversation_id=?", "redaction_state!='redacted'"]
    seg_params: list[Any] = [conversation_id]
    if clean_thread:
        msg_where.append("thread_id=?")
        msg_params.append(clean_thread)
        seg_where.append("thread_id=?")
        seg_params.append(clean_thread)
    with _sql().connect() as con:  # type: ignore[union-attr]
        message_row = con.execute(
            f"SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM conversation_messages WHERE {' AND '.join(msg_where)}",
            msg_params,
        ).fetchone()
        segment_row = con.execute(
            f"SELECT COUNT(*), COALESCE(MAX(end_seq), 0), COALESCE(SUM(message_count), 0) FROM conversation_segments WHERE {' AND '.join(seg_where)}",
            seg_params,
        ).fetchone()
    message_count = int(message_row[0] or 0)
    latest_seq = int(message_row[1] or 0)
    segment_count = int(segment_row[0] or 0)
    summarized_until_seq = int(segment_row[1] or 0)
    summarized_message_count = int(segment_row[2] or 0)
    if message_count == 0:
        status = "ok"
    elif segment_count == 0:
        status = "missing"
    elif summarized_until_seq < latest_seq or summarized_message_count < message_count:
        status = "stale"
    else:
        status = "ok"
    return {
        "schema": "adaos.conversation.segment_summary_health.v1",
        "status": status,
        "conversation_id": conversation_id,
        "thread_id": clean_thread or None,
        "message_count": message_count,
        "segment_count": segment_count,
        "summarized_message_count": summarized_message_count,
        "summarized_until_seq": summarized_until_seq,
        "latest_seq": latest_seq,
    }


def _segment_summary_text(messages: list[Mapping[str, Any]]) -> str:
    if not messages:
        return ""
    first = str(messages[0].get("text") or "").strip()
    last = str(messages[-1].get("text") or "").strip()
    roles = ", ".join(str(item.get("from") or item.get("role") or "unknown") for item in messages[:6])
    first = first[:180]
    last = last[:180]
    if len(messages) == 1 or first == last:
        return f"{len(messages)} message seq {messages[0].get('seq')}: {first}"
    return f"{len(messages)} messages seq {messages[0].get('seq')}-{messages[-1].get('seq')} ({roles}). First: {first} Last: {last}"


def remember(
    *,
    scope: str,
    owner: str,
    subject_id: str | None = None,
    key: str | None = None,
    text: str | None = None,
    value: Mapping[str, Any] | None = None,
    confidence: float | None = None,
    consent_state: str = "unknown",
    visibility: str | None = None,
    policy: Mapping[str, Any] | None = None,
    source_ref: Mapping[str, Any] | None = None,
    retention_class: str = "normal",
    retention_until: float | None = None,
    redaction_state: str = "active",
    redacted_at: float | None = None,
    redaction_reason: str | None = None,
    memory_id: str | None = None,
) -> str | None:
    if not ensure_schema():
        return None
    mid = _normalize_id(memory_id, "mem")
    now = time.time()
    stored_policy = dict(policy or {})
    clean_visibility = str(visibility or stored_policy.get("visibility") or "").strip()
    if clean_visibility:
        stored_policy["visibility"] = clean_visibility
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.execute(
            """
            INSERT INTO conversation_memory_items(
                memory_id, scope, owner, subject_id, key, text, value_json,
                confidence, consent_state, retention_class, retention_until,
                redaction_state, redacted_at, redaction_reason, policy_json,
                source_ref_json, created_at, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(memory_id) DO UPDATE SET
                scope=excluded.scope,
                owner=excluded.owner,
                subject_id=excluded.subject_id,
                key=excluded.key,
                text=excluded.text,
                value_json=excluded.value_json,
                confidence=excluded.confidence,
                consent_state=excluded.consent_state,
                retention_class=excluded.retention_class,
                retention_until=excluded.retention_until,
                redaction_state=excluded.redaction_state,
                redacted_at=excluded.redacted_at,
                redaction_reason=excluded.redaction_reason,
                policy_json=excluded.policy_json,
                source_ref_json=excluded.source_ref_json,
                updated_at=excluded.updated_at
            """,
            (
                mid,
                scope,
                owner,
                subject_id,
                key,
                text,
                _json_dump(dict(value or {})),
                confidence,
                consent_state,
                str(retention_class or "normal").strip() or "normal",
                retention_until,
                str(redaction_state or "active").strip() or "active",
                redacted_at,
                str(redaction_reason or "").strip() or None,
                _json_dump(stored_policy),
                _json_dump(dict(source_ref or {})),
                now,
                now,
            ),
        )
        _memory_fts_upsert(
            con,
            memory_id=mid,
            scope=scope,
            owner=owner,
            subject_id=subject_id,
            key=key,
            text=text,
        )
        con.commit()
    return mid


def list_memory(
    *,
    scope: str | None = None,
    owner: str | None = None,
    subject_id: str | None = None,
    limit: int = 50,
    include_redacted: bool = False,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where: list[str] = []
    params: list[Any] = []
    if scope:
        where.append("scope=?")
        params.append(scope)
    if owner:
        where.append("owner=?")
        params.append(owner)
    if subject_id:
        where.append("subject_id=?")
        params.append(subject_id)
    if not include_redacted:
        where.append("redaction_state!='redacted'")
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""
    params.append(max(1, min(int(limit or 50), 200)))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT * FROM conversation_memory_items
            {sql_where}
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [_row_to_memory(row) for row in rows]


def search_memory(
    query: str,
    *,
    scope: str | None = None,
    owner: str | None = None,
    subject_id: str | None = None,
    limit: int = 50,
    include_redacted: bool = False,
) -> list[dict[str, Any]]:
    token = str(query or "").strip()
    if not token:
        return list_memory(
            scope=scope,
            owner=owner,
            subject_id=subject_id,
            limit=limit,
            include_redacted=include_redacted,
        )
    if not ensure_schema():
        return []
    safe_limit = max(1, min(int(limit or 50), 200))
    filters: list[str] = []
    params: list[Any] = []
    if scope:
        filters.append("m.scope=?")
        params.append(scope)
    if owner:
        filters.append("m.owner=?")
        params.append(owner)
    if subject_id:
        filters.append("m.subject_id=?")
        params.append(subject_id)
    if not include_redacted:
        filters.append("m.redaction_state!='redacted'")
    filter_sql = f"AND {' AND '.join(filters)}" if filters else ""
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        if _ensure_fts(con):
            try:
                rows = con.execute(
                    f"""
                    SELECT m.*, bm25(conversation_memory_fts) AS search_rank
                    FROM conversation_memory_fts
                    JOIN conversation_memory_items m ON m.memory_id=conversation_memory_fts.memory_id
                    WHERE conversation_memory_fts MATCH ? {filter_sql}
                    ORDER BY search_rank ASC, m.updated_at DESC
                    LIMIT ?
                    """,
                    [_fts_query(token), *params, safe_limit],
                ).fetchall()
                items = [_row_to_memory(row) for row in rows]
                for index, item in enumerate(items):
                    item["search"] = {"backend": "fts", "rank": float(rows[index]["search_rank"] or 0.0)}
                return items
            except sqlite3.Error:
                pass
        where = ["(m.text LIKE ? OR m.key LIKE ?)"]
        like_params: list[Any] = [f"%{token}%", f"%{token}%"]
        if scope:
            where.append("m.scope=?")
            like_params.append(scope)
        if owner:
            where.append("m.owner=?")
            like_params.append(owner)
        if subject_id:
            where.append("m.subject_id=?")
            like_params.append(subject_id)
        if not include_redacted:
            where.append("m.redaction_state!='redacted'")
        rows = con.execute(
            f"""
            SELECT m.* FROM conversation_memory_items m
            WHERE {' AND '.join(where)}
            ORDER BY
                CASE WHEN m.key=? THEN 0 ELSE 1 END,
                m.updated_at DESC
            LIMIT ?
            """,
            [*like_params, token, safe_limit],
        ).fetchall()
    items = [_row_to_memory(row) for row in rows]
    for item in items:
        item["search"] = {"backend": "like", "rank": None}
    return items


def forget_memory(
    *,
    memory_id: str | None = None,
    scope: str | None = None,
    owner: str | None = None,
    subject_id: str | None = None,
    key: str | None = None,
    reason: str = "user_request",
    hard_delete: bool = False,
) -> int:
    if not ensure_schema():
        return 0
    where: list[str] = []
    params: list[Any] = []
    if memory_id:
        where.append("memory_id=?")
        params.append(memory_id)
    if scope:
        where.append("scope=?")
        params.append(scope)
    if owner:
        where.append("owner=?")
        params.append(owner)
    if subject_id:
        where.append("subject_id=?")
        params.append(subject_id)
    if key:
        where.append("key=?")
        params.append(key)
    if not where:
        raise ValueError("memory_id or scoped selector is required")
    sql_where = " AND ".join(where)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        audit_conversation_id = _memory_selector_conversation_id(con, sql_where, params)
        if hard_delete:
            cur = con.execute(f"DELETE FROM conversation_memory_items WHERE {sql_where}", params)
        else:
            cur = con.execute(
                f"""
                UPDATE conversation_memory_items
                SET redaction_state='redacted',
                    redacted_at=?,
                    redaction_reason=?,
                    updated_at=?
                WHERE {sql_where}
                """,
                [time.time(), str(reason or "user_request").strip() or "user_request", time.time(), *params],
        )
        rowcount = int(cur.rowcount or 0)
        _append_audit_event_with_connection(
            con,
            event_type="conversation.privacy",
            action="hard_delete_memory" if hard_delete else "redact_memory",
            conversation_id=audit_conversation_id,
            status="completed" if rowcount else "not_found",
            reason=str(reason or "user_request").strip() or "user_request",
            counts={"memory": rowcount},
            meta={
                "memory_id": str(memory_id or "").strip() or None,
                "scope": str(scope or "").strip() or None,
                "owner": str(owner or "").strip() or None,
                "subject_id": str(subject_id or "").strip() or None,
                "key": str(key or "").strip() or None,
            },
        )
        return rowcount


def export_memory(
    *,
    memory_id: str | None = None,
    scope: str | None = None,
    owner: str | None = None,
    subject_id: str | None = None,
    key: str | None = None,
    include_redacted: bool = False,
    limit: int = 5000,
) -> dict[str, Any]:
    if not ensure_schema():
        return {
            "schema": "adaos.conversation.memory_export.v1",
            "ok": False,
            "memory": [],
            "counts": {"memory": 0},
            "error": "conversation_store_unavailable",
        }
    where: list[str] = []
    params: list[Any] = []
    if memory_id:
        where.append("memory_id=?")
        params.append(memory_id)
    if scope:
        where.append("scope=?")
        params.append(scope)
    if owner:
        where.append("owner=?")
        params.append(owner)
    if subject_id:
        where.append("subject_id=?")
        params.append(subject_id)
    if key:
        where.append("key=?")
        params.append(key)
    if not where:
        raise ValueError("memory_id or scoped selector is required")
    if not include_redacted:
        where.append("redaction_state!='redacted'")
    sql_where = " AND ".join(where)
    safe_limit = max(1, min(int(limit or 5000), 5000))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_memory_items
            WHERE {sql_where}
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
        items = [_row_to_memory(row) for row in rows]
        audit_conversation_id = _memory_items_conversation_id(items)
        audit = _append_audit_event_with_connection(
            con,
            event_type="conversation.privacy",
            action="export_memory",
            conversation_id=audit_conversation_id,
            status="completed",
            counts={"memory": len(items)},
            meta={
                "memory_id": str(memory_id or "").strip() or None,
                "scope": str(scope or "").strip() or None,
                "owner": str(owner or "").strip() or None,
                "subject_id": str(subject_id or "").strip() or None,
                "key": str(key or "").strip() or None,
                "include_redacted": bool(include_redacted),
                "limit": safe_limit,
            },
        )
    result = {
        "schema": "adaos.conversation.memory_export.v1",
        "ok": True,
        "memory": items,
        "include_redacted": bool(include_redacted),
        "counts": {"memory": len(items)},
    }
    if audit:
        result["audit_event_id"] = audit["audit_event_id"]
    return result


def _memory_selector_conversation_id(
    con: sqlite3.Connection,
    sql_where: str,
    params: Sequence[Any],
) -> str | None:
    rows = con.execute(
        f"""
        SELECT scope, subject_id
        FROM conversation_memory_items
        WHERE {sql_where}
        LIMIT 20
        """,
        list(params),
    ).fetchall()
    return _memory_items_conversation_id(
        [
            {
                "scope": str(row["scope"] or ""),
                "subject_id": str(row["subject_id"] or ""),
            }
            for row in rows
        ]
    )


def _memory_items_conversation_id(items: Sequence[Mapping[str, Any]]) -> str | None:
    conversation_ids = {
        str(item.get("subject_id") or "").strip()
        for item in items
        if str(item.get("scope") or "").strip() == "conversation"
        and str(item.get("subject_id") or "").strip()
    }
    if len(conversation_ids) == 1:
        return next(iter(conversation_ids))
    return None


def record_memory_consent(
    *,
    scope: str,
    owner: str,
    subject_id: str | None = None,
    consent_state: str,
    actor_owner: str | None = None,
    actor_id: str | None = None,
    reason: str = "user_request",
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    clean_scope = str(scope or "").strip()
    clean_owner = str(owner or "").strip()
    clean_subject = str(subject_id or "").strip() or None
    clean_state = str(consent_state or "").strip()
    if not clean_scope or not clean_owner or not clean_state:
        raise ValueError("scope, owner and consent_state are required")
    where = ["scope=?", "owner=?"]
    params: list[Any] = [clean_scope, clean_owner]
    if clean_subject is not None:
        where.append("subject_id=?")
        params.append(clean_subject)
    now = time.time()
    action = "revoke_memory_consent" if clean_state in {"revoked", "denied"} else "grant_memory_consent"
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"SELECT memory_id, policy_json FROM conversation_memory_items WHERE {' AND '.join(where)}",
            params,
        ).fetchall()
        for row in rows:
            stored_policy = _json_load(row["policy_json"], {})
            if not isinstance(stored_policy, dict):
                stored_policy = {}
            stored_policy.setdefault("consent_history", [])
            history = stored_policy["consent_history"] if isinstance(stored_policy["consent_history"], list) else []
            history.append({"state": clean_state, "reason": reason, "ts": now, **dict(policy or {})})
            stored_policy["consent_history"] = history[-20:]
            con.execute(
                """
                UPDATE conversation_memory_items
                SET consent_state=?, policy_json=?, updated_at=?
                WHERE memory_id=?
                """,
                (clean_state, _json_dump(stored_policy), now, row["memory_id"]),
            )
        event = _append_audit_event_with_connection(
            con,
            event_type="conversation.memory.consent.v1",
            action=action,
            actor_owner=actor_owner or owner,
            actor_id=actor_id,
            reason=reason,
            counts={"memory": len(rows)},
            meta={
                "scope": clean_scope,
                "owner": clean_owner,
                "subject_id": clean_subject,
                "consent_state": clean_state,
                "policy": dict(policy or {}),
            },
        )
        con.commit()
    return event


def _row_to_memory(row: sqlite3.Row) -> dict[str, Any]:
    policy = _json_load(row["policy_json"], {})
    if not isinstance(policy, dict):
        policy = {}
    return {
        "id": row["memory_id"],
        "scope": row["scope"],
        "owner": row["owner"],
        "subject_id": row["subject_id"],
        "key": row["key"],
        "text": row["text"],
        "value": _json_load(row["value_json"], {}),
        "confidence": row["confidence"],
        "consent_state": row["consent_state"],
        "retention_class": row["retention_class"],
        "retention_until": row["retention_until"],
        "redaction_state": row["redaction_state"],
        "redacted_at": row["redacted_at"],
        "redaction_reason": row["redaction_reason"],
        "visibility": str(policy.get("visibility") or "owner_only"),
        "policy": policy,
        "source_ref": _json_load(row["source_ref_json"], {}),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_turn_trace(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "turn_trace_id": row["turn_trace_id"],
        "conversation_id": row["conversation_id"],
        "message_id": row["message_id"],
        "webspace_id": row["webspace_id"],
        "channel_id": row["channel_id"],
        "agent_id": row["agent_id"],
        "selected_tool": row["selected_tool"],
        "policy_decision": _json_load(row["policy_decision_json"], {}),
        "renderer": _json_load(row["renderer_json"], {}),
        "status": row["status"],
        "summary": row["summary"],
        "retention_class": _row_value(row, "retention_class", "normal"),
        "retention_until": _row_value(row, "retention_until"),
        "redaction_state": _row_value(row, "redaction_state", "active"),
        "redacted_at": _row_value(row, "redacted_at"),
        "redaction_reason": _row_value(row, "redaction_reason"),
        "created_at": row["created_at"],
        "completed_at": row["completed_at"],
    }


def _row_to_audit_event(row: sqlite3.Row) -> dict[str, Any]:
    counts = _json_load(row["counts_json"], {})
    meta = _json_load(row["meta_json"], {})
    return {
        "audit_event_id": row["audit_event_id"],
        "event_type": row["event_type"],
        "action": row["action"],
        "status": row["status"],
        "conversation_id": row["conversation_id"],
        "actor_owner": row["actor_owner"],
        "actor_id": row["actor_id"],
        "reason": row["reason"],
        "counts": counts if isinstance(counts, dict) else {},
        "meta": meta if isinstance(meta, dict) else {},
        "created_at": row["created_at"],
    }


def start_turn_trace(
    *,
    webspace_id: str,
    conversation_id: str | None,
    channel_id: str | None,
    agent_id: str | None = None,
    selected_tool: str | None = None,
    policy_decision: Mapping[str, Any] | None = None,
    renderer: Mapping[str, Any] | None = None,
    message_id: str | None = None,
    turn_trace_id: str | None = None,
    summary: str | None = None,
) -> str | None:
    if not ensure_schema():
        return None
    trace_id = _normalize_id(turn_trace_id, "trace")
    now = time.time()
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.execute(
            """
            INSERT INTO conversation_turn_traces(
                turn_trace_id, conversation_id, message_id, webspace_id, channel_id,
                agent_id, selected_tool, policy_decision_json, renderer_json,
                status, summary, created_at, completed_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(turn_trace_id) DO UPDATE SET
                conversation_id=COALESCE(excluded.conversation_id, conversation_turn_traces.conversation_id),
                message_id=COALESCE(excluded.message_id, conversation_turn_traces.message_id),
                webspace_id=excluded.webspace_id,
                channel_id=COALESCE(excluded.channel_id, conversation_turn_traces.channel_id),
                agent_id=COALESCE(excluded.agent_id, conversation_turn_traces.agent_id),
                selected_tool=COALESCE(excluded.selected_tool, conversation_turn_traces.selected_tool),
                policy_decision_json=excluded.policy_decision_json,
                renderer_json=excluded.renderer_json,
                status=excluded.status,
                summary=COALESCE(excluded.summary, conversation_turn_traces.summary)
            """,
            (
                trace_id,
                conversation_id,
                message_id,
                webspace_id,
                channel_id,
                agent_id,
                selected_tool,
                _json_dump(dict(policy_decision or {})),
                _json_dump(dict(renderer or {})),
                "started",
                summary,
                now,
                None,
            ),
        )
        con.commit()
    return trace_id


def get_turn_trace(turn_trace_id: str) -> dict[str, Any] | None:
    trace_id = str(turn_trace_id or "").strip()
    if not trace_id or not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT * FROM conversation_turn_traces WHERE turn_trace_id=?",
            (trace_id,),
        ).fetchone()
    return _row_to_turn_trace(row) if row else None


def finish_turn_trace(
    turn_trace_id: str,
    *,
    status: str = "completed",
    summary: str | None = None,
    renderer: Mapping[str, Any] | None = None,
) -> bool:
    trace_id = str(turn_trace_id or "").strip()
    if not trace_id or not ensure_schema():
        return False
    fields = ["status=?", "completed_at=?"]
    params: list[Any] = [status, time.time()]
    if summary is not None:
        fields.append("summary=?")
        params.append(summary)
    if renderer is not None:
        fields.append("renderer_json=?")
        params.append(_json_dump(dict(renderer)))
    params.append(trace_id)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.execute(
            f"UPDATE conversation_turn_traces SET {', '.join(fields)} WHERE turn_trace_id=?",
            params,
        )
        con.commit()
    return True


def latest_turn_trace(*, webspace_id: str, conversation_id: str | None = None) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    where = ["webspace_id=?"]
    params: list[Any] = [webspace_id]
    if conversation_id:
        where.append("conversation_id=?")
        params.append(conversation_id)
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        row = con.execute(
            f"""
            SELECT * FROM conversation_turn_traces
            WHERE {' AND '.join(where)}
            ORDER BY created_at DESC
            LIMIT 1
            """,
            params,
        ).fetchone()
    if not row:
        return None
    return _row_to_turn_trace(row)


def list_turn_traces(
    *,
    conversation_id: str | None = None,
    webspace_id: str | None = None,
    limit: int = 500,
    ascending: bool = True,
    include_redacted: bool = False,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where: list[str] = []
    params: list[Any] = []
    if conversation_id:
        where.append("conversation_id=?")
        params.append(conversation_id)
    if webspace_id:
        where.append("webspace_id=?")
        params.append(webspace_id)
    if not include_redacted:
        where.append("redaction_state!='redacted'")
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""
    order = "ASC" if ascending else "DESC"
    safe_limit = max(1, min(int(limit or 500), 5000))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_turn_traces
            {sql_where}
            ORDER BY created_at {order}
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
    return [_row_to_turn_trace(row) for row in rows]


def append_audit_event(
    *,
    event_type: str,
    action: str,
    conversation_id: str | None = None,
    status: str = "completed",
    actor_owner: str | None = None,
    actor_id: str | None = None,
    reason: str | None = None,
    counts: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    audit_event_id: str | None = None,
) -> dict[str, Any] | None:
    if not ensure_schema():
        return None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        return _append_audit_event_with_connection(
            con,
            event_type=event_type,
            action=action,
            conversation_id=conversation_id,
            status=status,
            actor_owner=actor_owner,
            actor_id=actor_id,
            reason=reason,
            counts=counts,
            meta=meta,
            audit_event_id=audit_event_id,
        )


def _append_audit_event_with_connection(
    con: sqlite3.Connection,
    *,
    event_type: str,
    action: str,
    conversation_id: str | None = None,
    status: str = "completed",
    actor_owner: str | None = None,
    actor_id: str | None = None,
    reason: str | None = None,
    counts: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    audit_event_id: str | None = None,
) -> dict[str, Any]:
    event_id = _normalize_id(audit_event_id, "audit.conversation")
    now = time.time()
    con.execute(
        """
        INSERT INTO conversation_audit_events(
            audit_event_id, event_type, action, status, conversation_id,
            actor_owner, actor_id, reason, counts_json, meta_json, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            str(event_type or "conversation.audit").strip() or "conversation.audit",
            str(action or "unknown").strip() or "unknown",
            str(status or "completed").strip() or "completed",
            str(conversation_id or "").strip() or None,
            str(actor_owner or "").strip() or None,
            str(actor_id or "").strip() or None,
            str(reason or "").strip() or None,
            _json_dump(dict(counts or {})),
            _json_dump(dict(meta or {})),
            now,
        ),
    )
    con.commit()
    row = con.execute(
        "SELECT * FROM conversation_audit_events WHERE audit_event_id=?",
        (event_id,),
    ).fetchone()
    return _row_to_audit_event(row)


def list_audit_events(
    *,
    conversation_id: str | None = None,
    event_type: str | None = None,
    action: str | None = None,
    limit: int = 500,
    ascending: bool = False,
) -> list[dict[str, Any]]:
    if not ensure_schema():
        return []
    where: list[str] = []
    params: list[Any] = []
    if conversation_id:
        where.append("conversation_id=?")
        params.append(conversation_id)
    if event_type:
        where.append("event_type=?")
        params.append(event_type)
    if action:
        where.append("action=?")
        params.append(action)
    sql_where = f"WHERE {' AND '.join(where)}" if where else ""
    order = "ASC" if ascending else "DESC"
    safe_limit = max(1, min(int(limit or 500), 5000))
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        rows = con.execute(
            f"""
            SELECT *
            FROM conversation_audit_events
            {sql_where}
            ORDER BY created_at {order}
            LIMIT ?
            """,
            [*params, safe_limit],
        ).fetchall()
    return [_row_to_audit_event(row) for row in rows]


def export_conversation(
    conversation_id: str,
    *,
    include_redacted: bool = False,
    include_memory: bool = True,
    include_traces: bool = True,
    limit: int = 5000,
) -> dict[str, Any]:
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id is required")
    conversation = get_conversation(cid, include_redacted=include_redacted)
    messages = [
        item
        for item in list_messages(cid, limit=limit)
        if include_redacted or str(item.get("redaction_state") or "active") != "redacted"
    ]
    memory: list[dict[str, Any]] = []
    if include_memory:
        memory = list_memory(
            scope="conversation",
            subject_id=cid,
            limit=limit,
            include_redacted=include_redacted,
        )
    traces = (
        list_turn_traces(conversation_id=cid, limit=limit, include_redacted=include_redacted)
        if include_traces
        else []
    )
    result = {
        "schema": "adaos.conversation.export.v1",
        "conversation_id": cid,
        "conversation": conversation,
        "messages": messages,
        "memory": memory,
        "turn_traces": traces,
        "include_redacted": bool(include_redacted),
        "counts": {
            "messages": len(messages),
            "memory": len(memory),
            "turn_traces": len(traces),
        },
    }
    audit = append_audit_event(
        event_type="conversation.privacy",
        action="export_conversation",
        conversation_id=cid,
        status="completed",
        counts=result["counts"],
        meta={
            "include_redacted": bool(include_redacted),
            "include_memory": bool(include_memory),
            "include_traces": bool(include_traces),
            "limit": max(1, min(int(limit or 5000), 5000)),
        },
    )
    if audit:
        result["audit_event_id"] = audit["audit_event_id"]
    return result


def redact_conversation(
    conversation_id: str,
    *,
    reason: str = "user_request",
    hard_delete: bool = False,
    include_memory: bool = True,
    include_traces: bool = True,
) -> dict[str, Any]:
    cid = str(conversation_id or "").strip()
    if not cid:
        raise ValueError("conversation_id is required")
    if not ensure_schema():
        return {"ok": False, "conversation_id": cid, "error": "conversation_store_unavailable"}
    now = time.time()
    clean_reason = str(reason or "user_request").strip() or "user_request"
    counts: dict[str, int] = {"conversation": 0, "messages": 0, "memory": 0, "turn_traces": 0}
    audit_event_id: str | None = None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        if hard_delete:
            counts["turn_traces"] = int(
                con.execute("DELETE FROM conversation_turn_traces WHERE conversation_id=?", (cid,)).rowcount or 0
            )
            counts["messages"] = int(
                con.execute("DELETE FROM conversation_messages WHERE conversation_id=?", (cid,)).rowcount or 0
            )
            if include_memory:
                counts["memory"] = int(
                    con.execute(
                        "DELETE FROM conversation_memory_items WHERE scope='conversation' AND subject_id=?",
                        (cid,),
                    ).rowcount
                    or 0
                )
            counts["conversation"] = int(
                con.execute("DELETE FROM conversation_conversations WHERE conversation_id=?", (cid,)).rowcount or 0
            )
        else:
            counts["conversation"] = int(
                con.execute(
                    """
                    UPDATE conversation_conversations
                    SET redaction_state='redacted',
                        redacted_at=?,
                        redaction_reason=?,
                        updated_at=?
                    WHERE conversation_id=?
                    """,
                    (now, clean_reason, now, cid),
                ).rowcount
                or 0
            )
            counts["messages"] = int(
                con.execute(
                    """
                    UPDATE conversation_messages
                    SET redaction_state='redacted',
                        redacted_at=?,
                        redaction_reason=?
                    WHERE conversation_id=?
                    """,
                    (now, clean_reason, cid),
                ).rowcount
                or 0
            )
            if include_memory:
                counts["memory"] = int(
                    con.execute(
                        """
                        UPDATE conversation_memory_items
                        SET redaction_state='redacted',
                            redacted_at=?,
                            redaction_reason=?,
                            updated_at=?
                        WHERE scope='conversation' AND subject_id=?
                        """,
                        (now, clean_reason, now, cid),
                    ).rowcount
                    or 0
                )
            if include_traces:
                counts["turn_traces"] = int(
                    con.execute(
                        """
                        UPDATE conversation_turn_traces
                        SET redaction_state='redacted',
                            redacted_at=?,
                            redaction_reason=?
                        WHERE conversation_id=?
                        """,
                        (now, clean_reason, cid),
                    ).rowcount
                    or 0
                )
        audit = _append_audit_event_with_connection(
            con,
            event_type="conversation.privacy",
            action="hard_delete_conversation" if hard_delete else "redact_conversation",
            conversation_id=cid,
            status="completed",
            reason=clean_reason,
            counts=counts,
            meta={"include_memory": bool(include_memory), "include_traces": bool(include_traces)},
        )
        audit_event_id = str(audit.get("audit_event_id") or "") or None
        con.commit()
    result = {
        "ok": True,
        "conversation_id": cid,
        "hard_delete": bool(hard_delete),
        "redaction_reason": clean_reason,
        "counts": counts,
    }
    if audit_event_id:
        result["audit_event_id"] = audit_event_id
    return result


def redact_messages(
    message_ids: Sequence[str],
    *,
    reason: str = "user_request",
) -> dict[str, Any]:
    """Soft-redact an explicit message set without hiding its conversation."""
    selected_ids = list(
        dict.fromkeys(str(message_id or "").strip() for message_id in message_ids if str(message_id or "").strip())
    )
    if not selected_ids:
        raise ValueError("message_ids are required")
    if not ensure_schema():
        return {"ok": False, "message_ids": selected_ids, "error": "conversation_store_unavailable"}
    now = time.time()
    clean_reason = str(reason or "user_request").strip() or "user_request"
    placeholders = ",".join("?" for _ in selected_ids)
    audit_event_id: str | None = None
    with _sql().connect() as con:  # type: ignore[union-attr]
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        rows = con.execute(
            f"SELECT message_id, conversation_id FROM conversation_messages WHERE message_id IN ({placeholders})",
            selected_ids,
        ).fetchall()
        found_ids = [str(row["message_id"]) for row in rows]
        conversation_ids = sorted({str(row["conversation_id"]) for row in rows})
        count = 0
        if found_ids:
            found_placeholders = ",".join("?" for _ in found_ids)
            count = int(
                con.execute(
                    f"""
                    UPDATE conversation_messages
                    SET redaction_state='redacted',
                        redacted_at=?,
                        redaction_reason=?
                    WHERE message_id IN ({found_placeholders})
                      AND redaction_state!='redacted'
                    """,
                    (now, clean_reason, *found_ids),
                ).rowcount
                or 0
            )
        audit = _append_audit_event_with_connection(
            con,
            event_type="conversation.privacy",
            action="redact_messages",
            conversation_id=conversation_ids[0] if len(conversation_ids) == 1 else None,
            status="completed",
            reason=clean_reason,
            counts={"messages": count, "requested": len(selected_ids), "found": len(found_ids)},
            meta={
                "message_ids": selected_ids,
                "conversation_ids": conversation_ids,
            },
        )
        audit_event_id = str(audit.get("audit_event_id") or "") or None
        con.commit()
    result: dict[str, Any] = {
        "ok": True,
        "message_ids": selected_ids,
        "conversation_ids": conversation_ids,
        "redaction_reason": clean_reason,
        "counts": {"messages": count, "requested": len(selected_ids), "found": len(found_ids)},
    }
    if audit_event_id:
        result["audit_event_id"] = audit_event_id
    return result
