"""Project the outcome of a confirmed Prototype launch into its Web chat message."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import sqlite3

from adaos.services.conversation_links import BUILDER_OWNER
from .surface import builder_turn_decision


_LOG = logging.getLogger(__name__)
_FEEDBACK = {
    "pending": "prototype_launch_preparing",
    "dispatching": "prototype_launch_preparing",
    "dispatched": "prototype_launch_dispatched",
    "succeeded": "prototype_launch_completed",
    "input_required": "prototype_launch_input_required",
    "rejected": "prototype_launch_rejected",
    "failed": "prototype_launch_failed",
    "cancelled": "prototype_launch_cancelled",
    "outcome_unknown": "prototype_launch_unconfirmed",
}


def is_web_prototype_launch(interaction, response):
    metadata = interaction.get("metadata") or {}
    route = response.get("metadata") or {}
    command = response.get("consumed_command") or {}
    return (
        interaction.get("owner") == BUILDER_OWNER
        and bool(metadata.get("proposal_digest"))
        and response.get("status") == "answered"
        and route.get("io_type") == "web"
        and (
            command.get("command") == "builder.prototype.edit"
            or command.get("value") == "builder.change.plan_and_start"
            and command.get("command") == "plan_prototype_change"
        )
    )


def stash_response_ref(item: Mapping) -> dict[str, str] | None:
    consumed = item.get("interaction_consumed")
    if not isinstance(consumed, Mapping):
        return None
    reference = {key: consumed.get(key) for key in ("interaction_id", "response_id")}
    if not all(isinstance(value, str) and 0 < len(value) <= 180 for value in reference.values()):
        return None
    return reference


def project(messages):
    """Keep feedback out of the stored transcript and bind it to its original card."""
    identifiers = [
        row["interaction_consumed"]["interaction_id"]
        for row in messages
        if row.get("interaction_consumed")
    ]
    if not identifiers:
        return messages, []

    from adaos.services.conversation_store import read_interaction_projection_inputs

    try:
        records = read_interaction_projection_inputs(identifiers)
    except (RuntimeError, sqlite3.Error):
        _LOG.warning("Builder launch feedback is temporarily unavailable", exc_info=True)
        records = {}
    visible, states = [], []
    for row in messages:
        consumed = row.get("interaction_consumed")
        if not consumed:
            visible.append(row)
            continue
        projected = {key: value for key, value in row.items() if key != "interaction_consumed"}
        visible.append(projected)
        exact = records.get(consumed["interaction_id"]) or {}
        interaction, response = exact.get("interaction") or {}, exact.get("response") or {}
        if (
            not is_web_prototype_launch(interaction, response)
            or response.get("response_id") != consumed["response_id"]
            or response["metadata"].get("source_message_id") != row.get("id")
            or any(interaction.get(key) != row.get(key) for key in ("conversation_id", "thread_id"))
        ):
            continue
        dispatch = exact.get("dispatch") or {}
        state = dispatch.get("status") or "pending"
        if state == "dispatched" and not (dispatch.get("outcome") or {}).get("attempt_id"):
            state = "outcome_unknown"
        decision = _FEEDBACK.get(state)
        if state == "rejected" and (dispatch.get("outcome") or {}).get("reason_code") == "prototype_current_source_unavailable":
            decision = "prototype_current_source_unavailable"
        if state == "succeeded":
            receipt = str((dispatch.get("outcome") or {}).get("receipt_ref") or "")
            if receipt.startswith("interface-locales:"):
                decision = "interface_locales_saved"
            elif receipt.startswith("localization-delta:sha256:"):
                decision = "locale_delta_ready"
            elif receipt.startswith("locale-current:sha256:"):
                decision = "locale_current"
            elif receipt.startswith("semantic-source-current:"):
                decision = "semantic_source_current"
        if decision:
            question = (dispatch.get("outcome") or {}).get("requested_input")
            label = (question if state == "input_required" and isinstance(question, str) and question.strip()
                     else builder_turn_decision(decision, (interaction.get("locale_context") or {}).get("locale")))
            projected["text"] = f"{row['text']}\n\n{label}"
            states.append((row["id"], state))
    return visible, states
