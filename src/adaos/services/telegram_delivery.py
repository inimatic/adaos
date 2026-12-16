from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator

from adaos.services.agent_context import get_ctx


ATTEMPT_SCHEMA = "adaos.telegram.outbound_attempt.v1"
_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS telegram_outbound_attempts (
        attempt_id TEXT PRIMARY KEY,
        operation_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL,
        payload_digest TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        claimed_at TEXT NOT NULL,
        completed_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_telegram_outbound_attempts_status
    ON telegram_outbound_attempts(status, claimed_at)
    """,
)


class TelegramDeliveryError(ValueError):
    """Raised when a transport receipt cannot be applied unambiguously."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sql() -> Any:
    try:
        sql = get_ctx().sql
    except Exception as exc:  # pragma: no cover - runtime wiring failure
        raise TelegramDeliveryError("durable AdaOS SQLite store is unavailable") from exc
    if not sql or not hasattr(sql, "connect"):
        raise TelegramDeliveryError("durable AdaOS SQLite store is unavailable")
    return sql


@lru_cache(maxsize=2)
def _abi(filename: str) -> dict[str, Any]:
    # Immutable packaged contract, not a cache of device/route authorization.
    path = Path(__file__).resolve().parents[1] / "abi" / filename
    return json.loads(path.read_text(encoding="utf-8"))


def _validator() -> Draft202012Validator:
    return Draft202012Validator(_abi("telegram.outbound_attempt.v1.schema.json"))


def validate_receipt(value: Mapping[str, Any]) -> dict[str, Any]:
    record = copy.deepcopy(dict(value))
    errors = sorted(
        Draft202012Validator(_abi("telegram.delivery_receipt.v1.schema.json")).iter_errors(record),
        key=lambda item: list(item.path),
    )
    if errors:
        raise TelegramDeliveryError(errors[0].message)
    return record


def _validate(value: Mapping[str, Any]) -> dict[str, Any]:
    record = copy.deepcopy(dict(value))
    errors = sorted(_validator().iter_errors(record), key=lambda item: list(item.path))
    if errors:
        raise TelegramDeliveryError(errors[0].message)
    return record


def _dump(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load(value: str) -> dict[str, Any]:
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise TelegramDeliveryError("stored Telegram delivery attempt is not an object")
    return parsed


def _schema_current(con) -> bool:
    # The table and its named owner index already are the database-local
    # prepared schema witness. No extra registry or process TTL is needed.
    # Retain the prior WAL preparation obligation on an unprepared database.
    return bool(
        con.execute("""SELECT COUNT(*) FROM sqlite_master WHERE
            (type='table' AND name='telegram_outbound_attempts')
            OR (type='index' AND name='idx_telegram_outbound_attempts_status'
                AND tbl_name='telegram_outbound_attempts')""").fetchone()[0] == 2
        and str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    )


def ensure_schema() -> None:
    sql = _sql()
    with sql.connect(read_only=True) as con:
        if _schema_current(con):
            return
    with sql.connect() as con:
        try:
            con.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        con.execute("BEGIN IMMEDIATE")
        if not _schema_current(con):
            for statement in _SCHEMA:
                con.execute(statement)
        con.commit()


def claim_outbound(
    operation_key: str,
    *,
    hub_id: str,
    bot_id: str | None = None,
    chat_id: str | None = None,
    message_count: int,
    routing_mode: str | None = None,
    content_digest: str | None = None,
    response_envelope_id: str | None = None,
    durable_attempt_id: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    immutable = {
        "operation_key": str(operation_key or "").strip(),
        "hub_id": str(hub_id or "").strip(),
        "bot_id": str(bot_id or "").strip(),
        "chat_id": str(chat_id or "").strip(),
        "message_count": int(message_count),
        "response_envelope_id": str(response_envelope_id or "").strip() or None,
        "durable_attempt_id": str(durable_attempt_id or "").strip() or None,
    }
    if routing_mode is not None:
        immutable.update(routing_mode=routing_mode, bot_id=bot_id, chat_id=chat_id)
    if content_digest is not None:
        immutable["content_digest"] = content_digest
    payload_digest = "sha256:" + hashlib.sha256(_dump(immutable).encode("utf-8")).hexdigest()
    timestamp = now or _now()
    record = _validate(
        {
            "schema": ATTEMPT_SCHEMA,
            "attempt_id": f"tg-delivery.{uuid.uuid4().hex}",
            **immutable,
            "status": "claimed",
            "payload_digest": payload_digest,
            "receipt": None,
            "error": None,
            "claimed_at": timestamp,
            "completed_at": None,
        }
    )
    sql = _sql()
    def current_attempt(row):
        current = _validate(_load(row[0]))
        if current["payload_digest"] != payload_digest:
            raise TelegramDeliveryError("Telegram operation key idempotency conflict")
        return current

    # Existing operations are addressed observations of the durable owner.
    # Do not acquire a writer just to return the same immutable claim/receipt.
    # A missing row is not an insertion authorization: recheck under the
    # native unique-key transaction before creating any new attempt.
    with sql.connect(read_only=True) as con:
        prepared = _schema_current(con)
        if prepared:
            row = con.execute("SELECT payload_json FROM telegram_outbound_attempts WHERE operation_key=?",
                              (record["operation_key"],)).fetchone()
            if row:
                return current_attempt(row)
    if not prepared:
        ensure_schema()
    with sql.connect() as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT payload_json FROM telegram_outbound_attempts WHERE operation_key=?",
            (record["operation_key"],),
        ).fetchone()
        if row:
            con.rollback()
            return current_attempt(row)
        con.execute(
            """
            INSERT INTO telegram_outbound_attempts(
                attempt_id, operation_key, status, payload_digest, payload_json,
                claimed_at, completed_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                record["attempt_id"], record["operation_key"], record["status"],
                record["payload_digest"], _dump(record), record["claimed_at"], None,
            ),
        )
        con.commit()
    return record


def get_attempt(attempt_id: str) -> dict[str, Any] | None:
    sql = _sql()
    query = "SELECT payload_json FROM telegram_outbound_attempts WHERE attempt_id=?"
    args = (str(attempt_id or "").strip(),)
    with sql.connect(read_only=True) as con:
        prepared = _schema_current(con)
        row = con.execute(query, args).fetchone() if prepared else None
    if not prepared:
        ensure_schema()
        with sql.connect(read_only=True) as con:
            row = con.execute(query, args).fetchone()
    return _validate(_load(row[0])) if row else None


def complete_outbound(
    attempt_id: str,
    *,
    delivered: bool,
    receipt: Mapping[str, Any] | None = None,
    error: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    ensure_schema()
    timestamp = now or _now()
    with _sql().connect() as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT payload_json FROM telegram_outbound_attempts WHERE attempt_id=?",
            (str(attempt_id or "").strip(),),
        ).fetchone()
        if not row:
            con.rollback()
            raise TelegramDeliveryError(f"Telegram delivery attempt not found: {attempt_id}")
        attempt = _validate(_load(row["payload_json"]))
        if receipt and receipt.get("operation_key") is not None and receipt["operation_key"] != attempt["operation_key"]:
            raise TelegramDeliveryError("Telegram receipt operation key mismatch")
        if delivered and not (receipt or {}).get("external_message_ids"):
            raise TelegramDeliveryError("Telegram delivery needs external message identifiers")
        if attempt["status"] in {"delivered", "deduplicated"} or (attempt["status"] == "failed" and not delivered):
            con.rollback()
            return attempt
        if attempt["status"] == "failed":
            attempt["receipt_history"] = [{
                "receipt": attempt["receipt"], "error": attempt["error"],
                "completed_at": attempt["completed_at"],
            }]
        attempt["status"] = "delivered" if delivered else "failed"
        attempt["receipt"] = copy.deepcopy(dict(receipt or {})) or None
        attempt["error"] = None if delivered else str(error or "telegram_delivery_failed")[:4000]
        attempt["completed_at"] = timestamp
        attempt = _validate(attempt)
        con.execute(
            "UPDATE telegram_outbound_attempts SET status=?, payload_json=?, completed_at=? WHERE attempt_id=?",
            (attempt["status"], _dump(attempt), timestamp, attempt["attempt_id"]),
        )
        con.commit()
    return attempt


def reconcile_builder_duplicate(
    attempt_id: str, *, receipt: Mapping[str, Any], now: str | None = None,
) -> dict[str, Any]:
    """Account for Root's duplicate acknowledgement using a real delivery.

    A suppressed send has no new Bot message ID. Keep that acknowledgement and
    a separate reference to an already delivered, identical Builder message on
    the same configured route; never manufacture a fresh delivery receipt.
    """
    ensure_schema()
    timestamp = now or _now()
    with _sql().connect() as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT payload_json FROM telegram_outbound_attempts WHERE attempt_id=?",
                          (attempt_id,)).fetchone()
        if not row:
            raise TelegramDeliveryError(f"Telegram delivery attempt not found: {attempt_id}")
        attempt = _validate(_load(row["payload_json"]))
        if (receipt.get("operation_key") != attempt["operation_key"]
                or receipt.get("external_message_ids")
                or int(receipt.get("duplicate_suppressed") or 0) < 1):
            raise TelegramDeliveryError("Telegram duplicate acknowledgement is not bound to this operation")
        if (not attempt["operation_key"].startswith("builder-notify:")
                or attempt.get("routing_mode") != "hub_pairing"
                or attempt["message_count"] != 1 or not attempt.get("content_digest")
                or attempt.get("durable_attempt_id")):
            raise TelegramDeliveryError("Only single Builder route notifications support duplicate references")
        if attempt["status"] in {"delivered", "deduplicated"}:
            con.rollback()
            return attempt
        reference = None
        identity_fields = ("hub_id", "bot_id", "chat_id", "routing_mode", "message_count", "content_digest")
        rows = con.execute("SELECT payload_json FROM telegram_outbound_attempts WHERE status='delivered' ORDER BY completed_at DESC")
        for candidate_row in rows:
            candidate = _validate(_load(candidate_row["payload_json"]))
            proof = candidate.get("receipt") or {}
            if (candidate["operation_key"].startswith("builder-notify:")
                    and all(candidate.get(key) == attempt.get(key) for key in identity_fields)
                    and proof.get("operation_key") == candidate["operation_key"]
                    and proof.get("external_message_ids")):
                reference = candidate
                break
        if reference is None:
            raise TelegramDeliveryError("Telegram duplicate has no matching proven Builder delivery")
        if attempt["status"] == "failed":
            attempt["receipt_history"] = [{"receipt": attempt["receipt"], "error": attempt["error"],
                                           "completed_at": attempt["completed_at"]}]
        attempt.update(status="deduplicated", duplicate_of=reference["attempt_id"],
                       delivery_reference={"attempt_id": reference["attempt_id"],
                                           "operation_key": reference["operation_key"],
                                           "external_message_ids": reference["receipt"]["external_message_ids"]},
                       receipt=copy.deepcopy(dict(receipt)), error=None, completed_at=timestamp)
        attempt = _validate(attempt)
        con.execute("UPDATE telegram_outbound_attempts SET status=?, payload_json=?, completed_at=? WHERE attempt_id=?",
                    (attempt["status"], _dump(attempt), timestamp, attempt_id))
        con.commit()
    return attempt
