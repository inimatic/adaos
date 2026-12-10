"""Verify one accepted Builder turn against local Core and provider delivery receipts.

Run on the enrolled Hub with the source message ID from the test conversation.
The report contains counts and outcomes. Chat addresses and content stay on the Hub.
"""
import argparse
import hashlib
import json
import sqlite3

from adaos.services.conversation_interaction_updates import edit_address_digest
from adaos.services.router import max_projection, telegram_projection


def _receipt_ids(row, channel):
    receipt = json.loads(row["receipt"] or "{}")
    if (receipt.get("transport") == channel and receipt.get("delivered") is True
            and receipt.get("operation_key") == row["operation_key"]
            and receipt.get("delivery_attempt_id") == row["attempt_id"]):
        return receipt.get("external_message_ids") or []
    return []


def observe(connection, source_id, channel):
    connection.row_factory = sqlite3.Row
    reply_id = "m.inference." + hashlib.sha256(source_id.encode()).hexdigest()
    turn = connection.execute(
        """SELECT t.job_id, t.reply_id, t.delivery_done, t.delivery_outcome, t.external_id, t.web_revision,
                  t.route_json, f.meta_json AS reply_meta, f.text AS reply_text,
                  json_extract(t.route_json, '$.io_type') AS transport,
                  f.message_id IS NOT NULL AS final_present,
                  json_extract(f.meta_json, '$.dialog_error_class') IS NOT NULL AS dialog_failed
           FROM conversation_messages h JOIN conversation_inference_turns t ON t.source_id=h.message_id
           LEFT JOIN conversation_messages f ON f.message_id=t.reply_id
               AND f.conversation_id=h.conversation_id AND f.thread_id IS h.thread_id
               AND f.webspace_id=h.webspace_id AND f.channel_id=h.channel_id AND f.owner=h.owner
               AND f.role!='user' AND f.redaction_state='active'
           WHERE h.message_id=? AND (t.reply_id=? OR
                 (json_extract(h.payload_json,'$.conversation_id')=h.conversation_id||'.'||h.webspace_id
                  AND f.turn_trace_id=h.turn_trace_id AND f.request_id=h.request_id
                  AND json_extract(f.meta_json,'$.source_message_id')=h.message_id))
               AND h.role='user' AND h.redaction_state='active'
               AND h.channel_id='builder' AND h.owner='skill:builder_skill'""",
        (source_id, reply_id),
    ).fetchone()
    if not turn or (turn["transport"] or "web") != channel or not turn["job_id"]:
        return {"channel": channel, "status": "accepted_turn_not_observed"}
    report = {"channel": channel, "status": "awaiting_final", "final_in_history": bool(turn["final_present"])}
    if turn["final_present"]:
        report["dialog_error"] = bool(turn["dialog_failed"])
    if not turn["delivery_done"]:
        return report
    expected_outcome = "web" if channel == "web" else "delivered"
    if (not turn["final_present"] or turn["web_revision"] != -1
            or turn["delivery_outcome"] != expected_outcome):
        return {**report, "status": "incomplete", "delivery_outcome": turn["delivery_outcome"]}
    if channel == "web":
        return {**report, "status": "reply_recorded"}

    route = {**json.loads(turn["route_json"] or "{}"), **json.loads(turn["reply_meta"] or "{}")}
    if channel == "telegram":
        query = """SELECT attempt_id, operation_key, status, json_extract(payload_json, '$.receipt') AS receipt
                   FROM telegram_outbound_attempts"""
        dialog_key = telegram_projection.dialog_operation_key(
            str(route.get("hub_id") or "hub"), str(route.get("bot_id") or "main-bot"),
            str(route.get("chat_id") or ""), turn["reply_id"])
    else:
        query = """SELECT attempt_id, operation_key, status, receipt_json AS receipt FROM max_outbound_attempts"""
        dialog_key = max_projection.dialog_operation_key(
            max_projection.dialog_target(route), turn["reply_id"], turn["reply_text"].strip())
    separate = connection.execute(query + " WHERE operation_key=?", (dialog_key,)).fetchone()
    report["separate_dialog_sends"] = 0
    if separate:
        if separate["status"] != "delivered":
            return {**report, "status": "separate_dialog_attempt", "separate_state": separate["status"]}
        if not _receipt_ids(separate, channel):
            return {**report, "status": "unverified_receipt"}
        report["separate_dialog_sends"] = 1
    attempts = connection.execute(
        query + """ WHERE status='delivered' AND (operation_key GLOB ? OR operation_key GLOB ?)""",
        (f"inference:{reply_id}:*", f"inference-edit:{reply_id}.*"),
    ).fetchall()
    original = str(turn["external_id"] or "")
    address = edit_address_digest(channel, original)
    waits, final_edits, direct_finals = 0, 0, 0
    for row in attempts:
        key = row["operation_key"]
        identifiers = _receipt_ids(row, channel)
        if not identifiers:
            return {**report, "status": "unverified_receipt"}
        if key.endswith(":tail"):
            continue
        if not original or str(identifiers[0]) != original:
            return {**report, "status": "different_provider_message"}
        if key.startswith("inference-edit:"):
            if len(identifiers) != 1 or key.rsplit(":", 1)[-1] != address:
                return {**report, "status": "unverified_edit_address"}
            if key == f"inference-edit:{reply_id}.-1:{address}":
                final_edits += 1
        elif key == f"inference:{reply_id}:-1":
            direct_finals += 1
        elif key.removeprefix(f"inference:{reply_id}:").isdecimal():
            waits += 1
        else:
            return {**report, "status": "replacement_or_unrecognized_send"}

    report.update(initial_wait_sends=waits, final_edits=final_edits, direct_final_sends=direct_finals)
    if separate and turn["reply_id"] == reply_id:
        return {**report, "status": "duplicate_final_observed"}
    if (waits, final_edits, direct_finals) == (1, 1, 0):
        if turn["reply_id"] != reply_id:
            return {**report, "status": "historical_reply_reconciled"}
        return {**report, "status": "original_message_edited"}
    if (waits, final_edits, direct_finals) == (0, 0, 1):
        return {**report, "status": "final_sent_once"}
    return {**report, "status": "incomplete_receipts"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", choices=("web", "telegram", "max"), required=True)
    parser.add_argument("--source-message-id", required=True)
    parser.add_argument("--require-edit", action="store_true", help="Require a provider-confirmed edit of the first status")
    parser.add_argument("--require-no-dialog-error", action="store_true", help="Reject a delivered Router error message")
    args = parser.parse_args()
    if args.require_edit and args.channel == "web":
        parser.error("--require-edit applies to a messenger")
    from adaos.apps.bootstrap import init_ctx
    from adaos.services.agent_context import get_ctx
    init_ctx()
    with get_ctx().sql.connect(read_only=True) as con:
        # A concurrent delivery may otherwise change between the turn and receipt reads.
        con.execute("BEGIN")
        result = observe(con, args.source_message_id, args.channel)
    print(json.dumps(result, sort_keys=True))
    accepted = {"original_message_edited"} if args.require_edit else {
        "reply_recorded", "original_message_edited", "final_sent_once",
    }
    return 0 if result["status"] in accepted and (not args.require_no_dialog_error or result.get("dialog_error") is False) else 1


if __name__ == "__main__":
    raise SystemExit(main())
