"""Observe committed native button responses and edit their original message."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from typing import Any, Mapping

from adaos.domain import Event
from adaos.services.agent_context import get_ctx


_TEXT = {
    "accepted": ("Принято в работу", "Accepted for processing"),
    "selected": ("Выбрано", "Selected"),
    "succeeded": ("Выполнено", "Completed"),
    "failed": ("Не удалось выполнить", "Failed"),
    "rejected": ("Действие отклонено", "Action rejected"),
    "cancelled": ("Действие отменено", "Action cancelled"),
    "input_required": ("Требуется ваше решение", "Your input is needed"),
    "outcome_unknown": ("Результат пока не подтверждён", "Outcome not confirmed"),
}
_FINAL = frozenset(_TEXT) - {"accepted", "selected"}


def verified_copy(presentation, response, *, transport_verified):
    """Only ingress can attest a native callback. A returned message address alone cannot."""
    if transport_verified is not True or not presentation or response.get("status") != "answered":
        return None
    meta = response.get("metadata") or {}
    receipt = response.get("assurance_receipt") or {}
    transport = meta.get("io_type")
    if (transport not in {"telegram", "max"} or meta.get("legacy_text_action")
            or receipt.get("admitted") is not True
            or not str(response.get("action_token") or "").startswith("ia:")
            or receipt.get("presentation_id") != presentation.get("presentation_id")
            or (presentation.get("metadata") or {}).get("transport") != transport):
        return None
    keys = ("hub_id", "bot_id", "chat_id", "user_id") + (("binding_id",) if transport == "max" else ())
    target = {key: str(meta.get(key) or "").strip() for key in keys}
    if (not all(target.values()) or response["actor_id"] != f"transport:{transport}:{target['user_id']}"
            or str(getattr(getattr(get_ctx(), "config", None), "subnet_id", "") or "") != target["hub_id"]):
        return None
    source = response.get("source_message_ref") or {}
    mid = str(meta.get(f"{transport}_source_message_id") or "")
    callback = str(meta.get("telegram_callback_query_id" if transport == "telegram" else "max_callback_id") or "")
    if (not mid or len(mid) > 240 or not mid.isprintable() or not callback or len(callback) > 512
            or source.get("transport") != transport or str(source.get("message_id")) != mid
            or str(source.get("bot_id")) != target["bot_id"] or str(source.get("chat_id")) != target["chat_id"]):
        return None
    if transport == "telegram" and not (mid.isascii() and mid.isdigit() and 0 < int(mid) < 2**53):
        return None
    command = response.get("consumed_command") or {}
    semantics = command.get("semantics") or {}
    if not command:
        return None
    target_ref = command.get("target_ref") or {}
    label = str(command.get("label") or command.get("command") or "")[:160]
    if command.get("command") == "builder.project.select" and target_ref.get("id"):
        title, identity = target_ref.get("title"), target_ref["id"]
        label = f"{title} ({identity})" if title and title != identity else str(identity)
    if meta.get("webspace_id"):
        target["webspace_id"] = str(meta["webspace_id"])
    language = str(meta.get("lang") or (presentation.get("metadata") or {}).get("locale") or "ru")
    asynchronous = (semantics.get("executor") != "client"
                    and semantics.get("effect_class") not in {"navigation", "observation", "decision", "scheduling"}
                    and command.get("command") != "builder.project.select")
    return {"transport": transport, "target": target, "message_id": mid,
            "prompt": str(presentation.get("prompt") or "")[:4000], "label": label[:160],
            "language": language, "initial": "accepted" if asynchronous else "selected"}


def record(con, response_id: str, copy: Mapping[str, Any]) -> None:
    con.execute("""INSERT INTO conversation_interaction_message_edits
        (response_id, copy_json, desired, sending, due) VALUES (?,?,?,?,0)""",
        (response_id, json.dumps(copy, ensure_ascii=False), copy["initial"], copy["initial"]))


def observe_outcome(con, response_id: str, status: str) -> bool:
    if status not in _FINAL:
        return False
    change = con.execute("""UPDATE conversation_interaction_message_edits SET desired=?,
        due=CASE WHEN lease IS NULL THEN 0 ELSE due END
        WHERE response_id=? AND desired='accepted'""", (status, response_id))
    return change.rowcount > 0


def wake() -> None:
    from adaos.services.conversation_delivery import notify_delivery_ready
    notify_delivery_ready()


def provider_receipt_committed(receipt: Mapping[str, Any]) -> None:
    """Wake only the in-flight provider edit; its ledger still proves the destination."""
    key = str(receipt.get("operation_key") or "")
    if not key.startswith("ia-edit:"):
        return
    with get_ctx().sql.connect() as con:
        changed = con.execute("""UPDATE conversation_interaction_message_edits SET receipt_due=1,
            due=CASE WHEN lease IS NULL THEN 0 ELSE due END WHERE operation_key=?""", (key,))
        con.commit()
    if changed.rowcount:
        wake()


def edit_address_digest(transport: str, message_id: str) -> str:
    return hashlib.sha256(json.dumps([transport, message_id], separators=(",", ":")).encode()).hexdigest()


def validate_provider_receipt(receipt: Mapping[str, Any]) -> None:
    """Verify positive proof even after the completed projection has been cleaned up."""
    key = str(receipt.get("operation_key") or "")
    if not key.startswith(("ia-edit:", "inference-edit:")) or receipt.get("delivered") is not True:
        return
    fields = key.split(":")
    ids = receipt.get("external_message_ids")
    transport = receipt.get("transport")
    if (len(fields) != 3 or transport not in {"telegram", "max"} or not isinstance(ids, list)
            or len(ids) != 1 or not isinstance(ids[0], str) or fields[2] != edit_address_digest(transport, ids[0])):
        raise ValueError("Interaction edit receipt does not match the original provider message")


def _edit_text(copy: dict, stage: str) -> str:
    locale = 0 if copy["language"].lower().startswith("ru") else 1
    status = _TEXT[stage][locale]
    suffix = f"{status} · {copy['label']}" if copy["label"] else status
    # Keep one provider message even when the prompt contains surrogate pairs.
    limit = 3000
    remaining = max(0, limit * 2 - len(("\n\n" + suffix).encode("utf-16-le")))
    prompt = copy["prompt"].encode("utf-16-le")[:remaining].decode("utf-16-le", errors="ignore").rstrip()
    return f"{prompt}\n\n{suffix}" if prompt else suffix


def _reconcile_transport(bus, row, stage, key, now):
    from adaos.services import max_delivery, telegram_delivery

    copy = json.loads(row["copy_json"])
    route, mid = copy["target"], copy["message_id"]
    options = {"edit_message_id": int(mid) if copy["transport"] == "telegram" else mid}
    text = _edit_text(copy, stage)
    messages = [{"type": "text", "text": text}]
    if copy["transport"] == "max":
        attempt = max_delivery.queue(operation_key=key, target=route, messages=messages, options=options)
        receipt = json.loads(attempt.get("receipt_json") or "{}")
    else:
        attempt = telegram_delivery.claim_outbound(key, hub_id=route["hub_id"], bot_id=route["bot_id"],
            chat_id=route["chat_id"], message_count=1,
            content_digest="sha256:" + hashlib.sha256(json.dumps([options, messages], sort_keys=True).encode()).hexdigest())
        receipt = attempt.get("receipt") or {}
        if attempt["status"] == "claimed":
            # The relay deduplicates this exact operation key after a disconnect.
            protocol = {"delivery_class": "must_not_lose", "message_type": "interaction_presentation_update",
                "flow_id": "hub_root.integration.telegram", "operation_key": key, "delivery_attempt_id": attempt["attempt_id"],
                "authority_epoch": "hub:" + route["hub_id"], "issued_at": now, "ttl_ms": 600000,
                "stream_id": f"hub-integration:telegram:{route['hub_id']}:{route['bot_id']}:{route['chat_id']}",
                "message_id": "tgmsg:" + key.split(":")[1][:24], "source_message_id": mid,
                "presentation_state": stage, "receipt_subject": "tg.receipt." + route["hub_id"]}
            bus.publish(Event(type=f"tg.output.{route['bot_id']}.chat.{route['chat_id']}",
                source="router.interaction.presentation", ts=now,
                payload={"target": {k: route[k] for k in ("hub_id", "bot_id", "chat_id")},
                         "messages": messages, "options": options, "_protocol": protocol}))
    delivered = (attempt["status"] == "delivered" and receipt.get("delivered") is True
                 and receipt.get("transport") == copy["transport"]
                 and receipt.get("operation_key") == key and receipt.get("delivery_attempt_id") == attempt["attempt_id"]
                 and [str(x) for x in receipt.get("external_message_ids") or []] == [mid])
    return delivered, attempt["status"] == "failed"


def reconcile_once(bus, *, now=None) -> bool:
    """Project one due response. Domain operations are never called during recovery."""
    if bus is None:
        return False
    from adaos.services import conversation_store

    if not conversation_store.ensure_schema():
        return False
    now = time.time() if now is None else now
    sql = get_ctx().sql
    due = "SELECT response_id FROM conversation_interaction_message_edits WHERE due<=? ORDER BY due,response_id LIMIT 1"
    with sql.connect() as con:
        con.row_factory = sqlite3.Row
        if not con.execute(due, (now,)).fetchone():
            return False
        con.execute("BEGIN IMMEDIATE")
        hit = con.execute(due, (now,)).fetchone()
        if not hit:
            return False
        row = con.execute("SELECT * FROM conversation_interaction_message_edits WHERE response_id=?", (hit[0],)).fetchone()
        stage = row["sending"] or row["desired"]
        copy = json.loads(row["copy_json"])
        key = "ia-edit:" + hashlib.sha256(f"{hit[0]}:{stage}".encode()).hexdigest() + ":" + edit_address_digest(
            copy["transport"], copy["message_id"])
        lease = uuid.uuid4().hex
        con.execute("""UPDATE conversation_interaction_message_edits SET sending=?,lease=?,due=?,
            operation_key=?,receipt_due=0 WHERE response_id=?""", (stage, lease, now + 30, key, hit[0]))
        con.commit()
    delivered, failed = _reconcile_transport(bus, row, stage, key, now)
    with sql.connect() as con:
        if delivered or failed:
            # A final write cannot overtake an in-flight acknowledgement. A definitive
            # failed acknowledgement can safely give way to a later committed outcome.
            if stage != "accepted":
                con.execute("DELETE FROM conversation_interaction_message_edits WHERE response_id=? AND lease=?",
                            (hit[0], lease))
            else:
                con.execute("""UPDATE conversation_interaction_message_edits SET sending=NULL,lease=NULL,operation_key=NULL,
                    due=CASE WHEN desired=? THEN NULL ELSE 0 END WHERE response_id=? AND lease=?""",
                    (stage, hit[0], lease))
        else:
            con.execute("""UPDATE conversation_interaction_message_edits SET lease=NULL,
                due=CASE WHEN receipt_due=1 THEN 0 ELSE ? END WHERE response_id=? AND lease=?""",
                        (now + 10, hit[0], lease))
        con.commit()
    return True
