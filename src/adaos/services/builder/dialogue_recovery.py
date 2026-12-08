"""Read a Builder dialogue job already admitted for this exact user turn."""

from __future__ import annotations

import json

from jsonschema import ValidationError

from adaos.services.builder import dialogue
from adaos.services.builder.surface import builder_turn_decision


def read_accepted(row):
    """A read-only observation. This path cannot make model calls or approve a proposal."""
    from adaos.services.ai.chatgpt import AccountError
    from adaos.services.root.client import RootHttpError

    receipt = json.loads(row["recovery_json"])
    lang = row["language"]
    try:
        if receipt["transport"] == "personal":
            record = _personal(row, receipt)
            telemetry = record.get("tool_telemetry") or {}
            context_read = telemetry.get("toolset") == dialogue.TOOLSET and any(
                call.get("name") == dialogue.READ["name"]
                and call.get("status") == "completed"
                for call in telemetry.get("tool_calls", ())
            )
        else:
            record = _managed(row, receipt)
            context_read = receipt["context_read"]
    except (PermissionError, KeyError, AccountError):
        return {"message": builder_turn_decision("dialogue_recovery_access", lang)}
    except RootHttpError as exc:
        if exc.status_code in {401, 403, 404, 410, 421}:
            return {"message": builder_turn_decision("dialogue_recovery_access", lang)}
        return {"reason": "processing"}

    status = record.get("status")
    if status in {"queued", "running"}:
        reason = record.get("wait_reason") if status == "queued" else None
        return {
            "reason": reason
            if reason in {"subscription", "provider", "service_demand"}
            else "processing"
        }
    error = record.get("error")
    code = error.get("error") if isinstance(error, dict) else error
    if status in {"cancelled", "canceled"} or code == "llm_cancelled":
        return {"message": builder_turn_decision("dialogue_cancelled", lang)}
    if status not in {"completed", "succeeded"}:
        decision = (
            "dialogue_outcome_unknown"
            if status == "interrupted"
            or record.get("recovery_required")
            or code == "llm_outcome_unknown"
            else "dialogue_provider_unavailable"
        )
        return {"message": builder_turn_decision(decision, lang)}
    if context_read and record.get("output_text"):
        try:
            answer = dialogue.recovered_text(record["output_text"])
        except (ValueError, ValidationError):
            return {"message": builder_turn_decision("dialogue_invalid_response", lang)}
        if answer:
            return {"message": answer}
    return {"message": builder_turn_decision("dialogue_recovery_context", lang)}


def _personal(row, receipt):
    from adaos.services.agent_context import get_ctx
    from adaos.services.ai.service import ai_service

    service = ai_service(get_ctx(), existing_only=True)
    if not service:
        raise PermissionError("missing_admitted_connection")
    record = service.job(row["principal"], "skill:builder_skill", row["job_id"])
    if (
        record.get("binding_ref") != receipt["binding"]
        or service.provider.binding_ref() != receipt["binding"]
    ):
        raise PermissionError("connection_changed")
    return record


def _managed(row, receipt):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.sdk.llm import llm_client
    from adaos.services.policy.caller import verified_caller

    origin = receipt["origin"]
    if not row["principal"].startswith("user:"):
        raise PermissionError("admitted_root_unavailable")
    # Bind the original viewer only around GET. The Root also verifies the
    # certificate and its journal's subnet and viewer for this job.
    with verified_caller(SubjectRef("user", row["principal"].removeprefix("user:"))):
        ctx = llm_client._current_ctx()
        http, config = llm_client._root_http_client(ctx)
        if origin not in llm_client._root_llm_base_urls(http):
            raise PermissionError("admitted_root_unavailable")
        if not llm_client._identity_headers(ctx, config).get("X-AdaOS-Inference-Viewer"):
            raise PermissionError("missing_admitted_viewer")
        record = llm_client.get_response_job(
            row["job_id"], base_url=origin, timeout=4, _poll_http=http, _poll_cfg=config
        )
    if (
        record.get("job_id") != row["job_id"]
        or record.get("request_id") != f"{row['source_id']}.dialogue.{row['step']}"
    ):
        raise PermissionError("job_scope_changed")
    return record
