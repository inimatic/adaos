"""Local continuation dispatch using the ordinary exact skill executor."""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import anyio
from fastapi.encoders import jsonable_encoder

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import InvocationAdmissionError, RuntimeClosureProviderIdentity
from adaos.domain.node_identity import node_identity_token
from adaos.services.agent_context import use_ctx
from adaos.services.invocation_journal import InvocationJournal
from adaos.services.policy.caller import verified_caller
from adaos.services.policy.invocation import admitted_invocation, verified_invocation
from adaos.services.tool_continuations import _connect, admitted_tool

from .invocation_attempt import ContinuationInvocationAttempt
from .invocation_authority import ApplicationInvocationAuthority
from .invocation_execution import prepare_component_binding, workspace_execution_lock
from .trial_runtime import NativeTrialRuntime


async def dispatch_exact_continuation(ctx: Any, path: Path, row: dict, record: dict) -> None:
    from adaos.apps.api.tool_bridge import ToolCall, _ready_trial_manager_singleflight, _skill_manager_for_context

    state = path.parent
    journal = InvocationJournal(state)
    body = ToolCall(**record["body"])
    skill, tool = body.tool.split(":", 1)

    def resolve():
        parent = journal.continuation_parent(**record["parent"])
        local_node = "node:" + (node_identity_token(getattr(ctx.config, "node_id", "")) or "local")
        if (parent.admitted_by != local_node or parent.executor_node_ref != local_node
                or parent.logical_target is not None or parent.approval_ref is not None
                or parent.effect != "local_write" or parent.binding.component_ref != f"skill:{skill}"
                or parent.binding.entry_point != f"{skill}.{tool}"
                or parent.input_digest != canonical_payload_digest(body.arguments)):
            raise InvocationAdmissionError("authority_invalid", "continuation_binding_changed")
        authority = ApplicationInvocationAuthority(state)
        selection = authority.recheck(parent.application)
        requirement = authority.component(selection, f"skill:{skill}", workspace_root=Path(ctx.paths.workspace_dir()))
        provider = requirement.provider.identity
        if provider != parent.binding.provider:
            raise InvocationAdmissionError("binding_mismatch", "continuation_provider_changed")
        if provider.runtime_root_ref == "workspace":
            return parent, requirement, None
        if isinstance(provider, RuntimeClosureProviderIdentity):
            app_id, digest = provider.consumer_application_id, provider.consumer_release_digest
        else:
            app_id, digest = parent.application.application_id, parent.application.release_digest
        runtime = NativeTrialRuntime.resolve(ctx, provider.runtime_root_ref.removeprefix("trial:"), digest, application_id=app_id)
        if runtime.component("skill", skill) != requirement.package:
            raise InvocationAdmissionError("binding_mismatch", "continuation_component_changed")
        return parent, requirement, runtime

    parent, requirement, trial = await anyio.to_thread.run_sync(resolve)
    manager = (await _ready_trial_manager_singleflight(trial, skill) if trial is not None
               else await _skill_manager_for_context(ctx))

    def verify_lease() -> None:
        with _connect(path) as db:
            current = db.execute(
                "SELECT 1 FROM continuations WHERE id=? AND status='running' AND lease=? AND expires>? AND lease_until>?",
                (row["id"], row["lease"], time.time(), time.time()),
            ).fetchone()
        if current is None:
            raise InvocationAdmissionError("cancelled", "continuation_lease_lost")

    def execute() -> None:
        with workspace_execution_lock(skill):
            verify_lease()
            binding, _ = prepare_component_binding(manager, requirement, tool)
            if binding != parent.binding:
                raise InvocationAdmissionError("binding_mismatch", "continuation_component_changed")
            deadline = min(row["expires"], time.time() + 60)
            attempt = ContinuationInvocationAttempt(
                parent, intent_key=f"core-continuation:{row['lease']}", deadline_at=deadline,
                journal=journal, verify_lease=verify_lease,
            )
            envelope = attempt.envelope
            reservation = journal.reserve(envelope, attempt.snapshot(), canonical_payload_digest(record["parent"]))
            if not reservation.owner:
                raise InvocationAdmissionError("authority_invalid", "continuation_attempt_already_reserved")
            try:
                with (use_ctx(manager.ctx), verified_caller(envelope.principal.actor, envelope.effective_scope),
                      verified_invocation(request_id=envelope.control.request_id,
                                          idempotency_key=envelope.control.idempotency_key,
                                          webspace_id=envelope.origin.webspace_id),
                      admitted_invocation(envelope, attempt=attempt),
                      admitted_tool(ctx, manager, body, None, mutating=True)):
                    result = manager.run_tool(skill, tool, body.arguments, timeout=max(0.001, deadline - time.time()))
                if not attempt.accepted():
                    raise InvocationAdmissionError("authority_invalid", "continuation_attempt_not_accepted")
                if isinstance(result, dict) and result.get("ok") is False:
                    attempt.finish("failed", failure_code="execution_failed", reason="continuation_tool_rejected")
                    raise InvocationAdmissionError("execution_failed", "continuation_tool_rejected")
                attempt.finish("completed", result_digest=canonical_payload_digest({"result": jsonable_encoder(result)}))
            except BaseException as exc:
                accepted = attempt.cancel()
                code = "outcome_unknown" if accepted else getattr(exc, "code", "execution_failed")
                outcome = "outcome_unknown" if accepted else "cancelled" if code == "cancelled" else "failed"
                attempt.finish(outcome, failure_code=code, reason=getattr(exc, "reason", "continuation_executor_failed"))
                raise

    await anyio.to_thread.run_sync(execute)
