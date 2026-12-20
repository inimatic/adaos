from __future__ import annotations
from typing import Any, Callable, Dict, Iterable, List, Tuple, Optional
import asyncio
import contextvars
from concurrent.futures import Future, ThreadPoolExecutor
import inspect
import logging
import os
import re
import time
import threading
from pathlib import Path
from types import SimpleNamespace
from adaos.sdk.data.bus import on, emit, _thread_safe_plain
from adaos.sdk.data.context import clear_current_skill
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.errors import SdkRuntimeNotInitialized
from adaos.sdk.io.context import io_meta
from adaos.domain.node_identity import node_identities_match
from adaos.services.node_config import load_config
from adaos.services.status.hot_events import HotEventBudget
from adaos.services.skill.activation import (
    load_skill_activation_policy,
    load_skill_stream_receiver_patterns,
    stream_receiver_event_admission,
    subscription_event_admission,
    subscription_strategy_for_policy,
)
from adaos.services.skill.declarations import runtime_skill_declarations_snapshot, runtime_stream_receiver_patterns

# публичные реестры (стабильные имена)
subscriptions: List[Tuple[str, Callable]] = []
tools_registry: Dict[str, Dict[str, Callable]] = {}
tools_meta: Dict[str, dict] = {}  # по qualname функции
event_payloads: Dict[str, dict] = {}  # topic -> schema
emits_map: Dict[str, set[str]] = {}  # qualname -> {topics}
_registered: bool = False  # внутренняя защита от двойной регистрации
_SUBSCRIPTIONS = subscriptions
_TOOLS = tools_registry
_LOG = logging.getLogger("adaos.sdk.subscriptions")
_SUBSCRIPTION_DENY_LOG_AT: Dict[str, float] = {}
_SUBSCRIPTION_DENY_LOG_INTERVAL_S = 5.0
_SUBSCRIPTION_COMPATIBILITY_REPORT_AT: Dict[str, float] = {}
_SUBSCRIPTION_COMPATIBILITY_LOCK = threading.Lock()
_SUBSCRIPTION_COMPATIBILITY_EXECUTOR: ThreadPoolExecutor | None = None
_SUBSCRIPTION_COMPATIBILITY_PENDING: set[str] = set()
_SUBSCRIPTION_COMPATIBILITY_MAX_PENDING = 64
_SKILL_SUBSCRIPTION_GENERATIONS: Dict[str, int] = {}
_REGISTERED_SKILL_SUBSCRIPTIONS: Dict[str, list[tuple[str, Callable]]] = {}
_STREAM_CONTROL_SUBSCRIPTION_TOPICS = {
    "webio.stream.snapshot.requested",
    "webio.stream.subscription.changed",
    "webio.yjs.snapshot.requested",
    "webio.yjs.subscription.changed",
}


def _stream_receiver_admission_enabled() -> bool:
    try:
        raw = str(os.getenv("ADAOS_SKILL_SUBSCRIPTION_RECEIVER_ADMISSION", "1") or "1").strip().lower()
    except Exception:
        return True
    return raw not in {"0", "false", "no", "off"}


def _stream_receiver_deny_logging_enabled() -> bool:
    try:
        raw = str(os.getenv("ADAOS_SKILL_SUBSCRIPTION_RECEIVER_DENY_LOG", "0") or "0").strip().lower()
    except Exception:
        return False
    return raw in {"1", "true", "yes", "on"}


def _stream_receiver_compatibility_reporting_enabled() -> bool:
    try:
        raw = str(
            os.getenv(
                "ADAOS_DEV_TICKET_RUNTIME_COMPATIBILITY",
                os.getenv("ADAOS_SKILL_SUBSCRIPTION_RECEIVER_DEV_TICKET", "1"),
            )
            or "1"
        ).strip().lower()
    except Exception:
        return True
    return raw not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(str(os.getenv(name, str(default)) or str(default)).strip()))
    except Exception:
        return max(minimum, int(default))


_CRITICAL_CONTROL_PLANE_SUBSCRIPTION_TOPICS = {
    "core.update.status",
    "hub.core_update.status",
    "subnet.member.link.up",
    "subnet.member.link.down",
    "subnet.member.snapshot.changed",
    "subnet.member.update.result",
}
_CRITICAL_CONTROL_PLANE_BUDGET = HotEventBudget(
    debounce_ms=_env_int("ADAOS_SKILL_SUBSCRIPTION_CRITICAL_DEBOUNCE_MS", 2000, minimum=0),
    window_ms=_env_int("ADAOS_SKILL_SUBSCRIPTION_CRITICAL_WINDOW_MS", 10000),
    max_events=_env_int("ADAOS_SKILL_SUBSCRIPTION_CRITICAL_MAX_EVENTS", 3),
)
_SUBSCRIPTION_CRITICAL_BYPASS_LOG_AT: Dict[str, float] = {}


def _topic_matches_any(topic: str, patterns: str) -> bool:
    try:
        topic0 = str(topic or "")
        for raw in str(patterns or "").split(","):
            pat = raw.strip()
            if not pat:
                continue
            if pat == "*" or topic0 == pat:
                return True
            if pat.endswith("*") and topic0.startswith(pat[:-1]):
                return True
        return False
    except Exception:
        return False


def _run_sync_subscription_in_thread(topic: str, *, skill_name: str | None = None) -> bool:
    """Keep synchronous skill handlers off the main event loop.

    Topic-level loop exemptions are reserved for core-owned handlers. Skill
    implementations can evolve independently and may start doing blocking I/O,
    so they must always retain the executor boundary.
    """

    try:
        if str(skill_name or "").strip():
            return True
        if str(os.getenv("ADAOS_SYNC_SUBSCRIPTION_TO_THREAD", "1") or "1").strip().lower() in {
            "0",
            "false",
            "no",
            "off",
        }:
            return False
        loop_patterns = os.getenv("ADAOS_SYNC_SUBSCRIPTION_LOOP_TOPICS", "")
        if loop_patterns and _topic_matches_any(topic, loop_patterns):
            return False
        patterns = os.getenv(
            "ADAOS_SYNC_SUBSCRIPTION_THREAD_TOPICS",
            "*",
        )
        return _topic_matches_any(topic, patterns)
    except Exception:
        return False


def _thread_safe_subscription_event(evt: Any) -> Any:
    if hasattr(evt, "payload"):
        payload = getattr(evt, "payload", None)
        safe_payload = _thread_safe_plain(payload)
        if safe_payload is payload:
            return evt
        return SimpleNamespace(
            type=getattr(evt, "type", None),
            payload=safe_payload,
            source=getattr(evt, "source", None),
            ts=getattr(evt, "ts", None),
        )
    if isinstance(evt, dict) and "payload" in evt:
        safe_evt = dict(evt)
        safe_evt["payload"] = _thread_safe_plain(evt.get("payload"))
        return safe_evt
    return _thread_safe_plain(evt)


def _local_node_id() -> str:
    try:
        conf = load_config()
        node_id = str(getattr(conf, "node_id", "") or "").strip()
        if node_id:
            return node_id
        nested = str(getattr(getattr(conf, "node_settings", None), "id", "") or "").strip()
        if nested:
            return nested
    except Exception:
        pass
    return ""


def _event_payload_dict(evt: object) -> dict[str, Any]:
    if isinstance(evt, dict):
        nested = evt.get("payload") if "payload" in evt and "type" in evt else None
        if isinstance(nested, dict):
            return nested
        return evt
    payload = getattr(evt, "payload", None) if hasattr(evt, "payload") else None
    if isinstance(payload, dict):
        return payload
    return {}


def _target_node_id_from_event(evt: object) -> str:
    payload = _event_payload_dict(evt)
    if not isinstance(payload, dict):
        return ""
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    return str(
        payload.get("target_node_id")
        or payload.get("node_target_id")
        or meta.get("target_node_id")
        or meta.get("node_target_id")
        or ""
    ).strip()


def _skill_event_targets_this_node(evt: object) -> bool:
    # WebIO snapshot/subscription requests are executed by the node that owns
    # the browser session.  In those events ``target_node_id`` selects the
    # node-scoped data/projection path; it is not an execution-routing address.
    # Treating it as routing drops remote-member projections at the hub before
    # the owning skill can materialize them.
    payload = _event_payload_dict(evt)
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    event_type = str(
        getattr(evt, "type", "")
        or meta.get("event_type")
        or ""
    ).strip()
    if event_type in _STREAM_CONTROL_SUBSCRIPTION_TOPICS:
        return True
    target_node_id = _target_node_id_from_event(evt)
    if not target_node_id:
        return True
    return node_identities_match(target_node_id, _local_node_id())


def _webspace_id_from_event(evt: object) -> str:
    payload = _event_payload_dict(evt)
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    return str(
        payload.get("webspace_id")
        or payload.get("workspace_id")
        or meta.get("webspace_id")
        or meta.get("workspace_id")
        or ""
    ).strip()


def _payload_value(payload: dict[str, Any], *names: str) -> str:
    for name in names:
        try:
            value = payload.get(name)
        except Exception:
            value = None
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _nested_payload(payload: dict[str, Any], *names: str) -> dict[str, Any]:
    for name in names:
        try:
            value = payload.get(name)
        except Exception:
            value = None
        if isinstance(value, dict):
            return value
    return {}


def _critical_control_plane_budget_key(skill_name: str | None, topic: str, evt: object) -> str:
    payload = _event_payload_dict(evt)
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    status = _nested_payload(payload, "status", "update_status")
    snapshot_update = _nested_payload(payload, "snapshot_update")
    snapshot_build = _nested_payload(payload, "snapshot_build")
    parts = [
        f"skill={skill_name or '-'}",
        f"webspace={_webspace_id_from_event(evt) or 'default'}",
        f"target={_target_node_id_from_event(evt) or _payload_value(payload, 'node_id', 'member_id') or '-'}",
        f"state={_payload_value(payload, 'state') or _payload_value(status, 'state') or _payload_value(snapshot_update, 'state') or '-'}",
        f"phase={_payload_value(payload, 'phase') or _payload_value(status, 'phase') or _payload_value(snapshot_update, 'phase') or '-'}",
        f"action={_payload_value(payload, 'action') or _payload_value(status, 'action') or _payload_value(snapshot_update, 'action') or '-'}",
        f"version={_payload_value(payload, 'target_version', 'target_rev') or _payload_value(status, 'target_version', 'target_rev') or '-'}",
        f"slot={_payload_value(payload, 'active_slot') or _payload_value(status, 'active_slot') or '-'}",
        f"commit={_payload_value(payload, 'active_git_short_commit') or _payload_value(status, 'active_git_short_commit') or _payload_value(snapshot_build, 'runtime_git_short_commit') or '-'}",
        f"event={str(getattr(evt, 'type', '') or topic or '').strip() or topic}",
    ]
    try:
        if isinstance(meta, dict):
            trace_id = _payload_value(meta, "trace_id", "yws_attempt_id", "event_id")
            if trace_id:
                parts.append(f"trace={trace_id}")
    except Exception:
        pass
    return "|".join(parts)


def _admit_critical_control_plane_subscription(
    skill_name: str | None,
    topic: str,
    evt: object,
    admission: dict[str, Any],
) -> dict[str, Any]:
    if admission.get("allowed", True):
        return admission
    topic_id = str(topic or "").strip()
    if topic_id not in _CRITICAL_CONTROL_PLANE_SUBSCRIPTION_TOPICS:
        return admission
    decision = _CRITICAL_CONTROL_PLANE_BUDGET.admit(
        topic_id,
        key=_critical_control_plane_budget_key(skill_name, topic_id, evt),
    )
    base = dict(admission or {})
    owner_guard_reason = str(base.get("reason") or "owner_guard_denied")
    base.update(
        {
            "governed": True,
            "critical_control_plane": True,
            "owner_guard_allowed": False,
            "owner_guard_reason": owner_guard_reason,
            "owner_guard_admission": dict(admission or {}),
            "hot_event": decision.to_dict(),
            "retry_after_s": float(decision.retry_after_ms or 0) / 1000.0,
        }
    )
    if decision.admitted:
        base.update(
            {
                "allowed": True,
                "reason": "critical_control_plane_budget",
            }
        )
        return base
    base.update(
        {
            "allowed": False,
            "reason": f"critical_control_plane_{decision.reason}",
        }
    )
    return base


def _admit_skill_subscription_yjs_work(skill_name: str | None, topic: str, evt: object) -> dict[str, Any]:
    if not skill_name:
        return {"allowed": True, "governed": False, "reason": "not_a_skill_subscription"}
    if str(topic or "").strip() in _STREAM_CONTROL_SUBSCRIPTION_TOPICS:
        return {
            "allowed": True,
            "governed": False,
            "reason": "stream_control_uses_stream_guard",
        }
    try:
        from adaos.services.yjs.owner_guard import admit_owner_work, skill_owner

        admission = admit_owner_work(
            webspace_id=_webspace_id_from_event(evt) or None,
            owner=skill_owner(skill_name),
            root_names=["data"],
            path=f"event/{topic}",
            source="sdk.subscription",
            channel="skill.subscription",
            work_kind="skill_subscription",
            tool=f"{skill_name}:subscribe:{topic}",
        )
        return _admit_critical_control_plane_subscription(skill_name, topic, evt, admission)
    except Exception:
        _LOG.debug(
            "failed to apply YJS owner guard for skill subscription skill=%s topic=%s",
            skill_name,
            topic,
            exc_info=True,
        )
        return {"allowed": True, "governed": False, "reason": "owner_guard_unavailable"}


def _log_subscription_critical_bypass(skill_name: str, topic: str, admission: dict[str, Any]) -> None:
    key = f"{admission.get('webspace_id') or '-'}:{skill_name}:{topic}:critical"
    now = time.monotonic()
    last = float(_SUBSCRIPTION_CRITICAL_BYPASS_LOG_AT.get(key) or 0.0)
    if now - last < _SUBSCRIPTION_DENY_LOG_INTERVAL_S:
        return
    _SUBSCRIPTION_CRITICAL_BYPASS_LOG_AT[key] = now
    hot_event = admission.get("hot_event") if isinstance(admission.get("hot_event"), dict) else {}
    _LOG.warning(
        "skill subscription admitted by critical control-plane budget skill=%s topic=%s owner=%s owner_guard_reason=%s budget_reason=%s key=%s",
        skill_name,
        topic,
        admission.get("owner") or f"skill:{skill_name}",
        admission.get("owner_guard_reason") or "-",
        hot_event.get("reason") or "-",
        hot_event.get("key") or "-",
    )


def _log_subscription_denied(skill_name: str, topic: str, admission: dict[str, Any]) -> None:
    key = f"{admission.get('webspace_id') or '-'}:{skill_name}:{topic}"
    now = time.monotonic()
    last = float(_SUBSCRIPTION_DENY_LOG_AT.get(key) or 0.0)
    if now - last < _SUBSCRIPTION_DENY_LOG_INTERVAL_S:
        return
    _SUBSCRIPTION_DENY_LOG_AT[key] = now
    quarantine = admission.get("quarantine") if isinstance(admission.get("quarantine"), dict) else {}
    _LOG.warning(
        "skill subscription skipped by YJS owner guard skill=%s topic=%s owner=%s reason=%s retry_after_s=%.1f trigger=%s",
        skill_name,
        topic,
        admission.get("owner") or f"skill:{skill_name}",
        admission.get("reason") or "owner_quarantined",
        float(admission.get("retry_after_s") or 0.0),
        quarantine.get("trigger") or admission.get("policy_state") or "-",
    )


def _log_subscription_activation_denied(skill_name: str, topic: str, admission: dict[str, Any]) -> None:
    key = f"{admission.get('webspace_id') or '-'}:{skill_name}:{topic}:activation"
    now = time.monotonic()
    last = float(_SUBSCRIPTION_DENY_LOG_AT.get(key) or 0.0)
    if now - last < _SUBSCRIPTION_DENY_LOG_INTERVAL_S:
        return
    _SUBSCRIPTION_DENY_LOG_AT[key] = now
    _LOG.info(
        "skill subscription skipped by activation policy skill=%s topic=%s mode=%s reason=%s webspace=%s active_scenario=%s required_scenarios=%s",
        skill_name,
        topic,
        admission.get("mode") or "-",
        admission.get("reason") or "activation_policy_denied",
        admission.get("webspace_id") or "-",
        admission.get("active_scenario") or "-",
        admission.get("required_scenarios") or [],
    )


def _log_subscription_receiver_denied(skill_name: str, topic: str, admission: dict[str, Any]) -> None:
    if not _stream_receiver_deny_logging_enabled():
        return
    key = f"{skill_name}:{topic}:{admission.get('receiver') or '-'}:receiver"
    now = time.monotonic()
    last = float(_SUBSCRIPTION_DENY_LOG_AT.get(key) or 0.0)
    if now - last < _SUBSCRIPTION_DENY_LOG_INTERVAL_S:
        return
    _SUBSCRIPTION_DENY_LOG_AT[key] = now
    _LOG.info(
        "skill subscription skipped by receiver policy skill=%s topic=%s receiver=%s reason=%s receiver_patterns=%s",
        skill_name,
        topic,
        admission.get("receiver") or "-",
        admission.get("reason") or "stream_receiver_not_declared",
        admission.get("receiver_patterns") or [],
    )


def _subscription_event_payload(evt: object) -> dict[str, Any]:
    if isinstance(evt, dict):
        payload = evt.get("payload") if "payload" in evt and "type" in evt else evt
        return dict(payload) if isinstance(payload, dict) else {}
    payload = getattr(evt, "payload", None)
    return dict(payload) if isinstance(payload, dict) else {}


def _subscription_event_type(evt: object, topic: str) -> str:
    if isinstance(evt, dict):
        return str(evt.get("type") or topic or "").strip()
    return str(getattr(evt, "type", None) or topic or "").strip()


def _report_subscription_receiver_policy_missing(
    skill_name: str | None,
    topic: str,
    evt: object,
    admission: dict[str, Any],
) -> Future | None:
    """Queue bounded diagnostics without delaying stream admission or the owner loop.

    Ticket persistence performs synchronous filesystem I/O and publishes through
    the synchronous YDoc bridge. Both must run outside the runtime event loop.
    Keep one worker and coalesce pending findings so a reconnect storm cannot
    create an unbounded second queue or starve the interactive executor.
    """
    global _SUBSCRIPTION_COMPATIBILITY_EXECUTOR
    if not _stream_receiver_compatibility_reporting_enabled():
        return
    if str(admission.get("reason") or "").strip() != "stream_receiver_policy_missing":
        return
    skill = str(skill_name or "").strip()
    if not skill or skill == "<unknown>":
        return
    payload = _subscription_event_payload(evt)
    receiver = str(
        admission.get("receiver")
        or payload.get("receiver")
        or payload.get("projection_slot")
        or payload.get("slot")
        or payload.get("stream")
        or ""
    ).strip()
    # The missing policy belongs to the skill. Reconnects may broadcast many
    # unrelated receivers and both snapshot/subscription events for each one.
    report_key = f"{skill}:stream_receiver_policy_missing"
    now = time.monotonic()
    interval_s = float(_env_int("ADAOS_DEV_TICKET_RUNTIME_COMPATIBILITY_REPORT_INTERVAL_S", 30, minimum=0))
    with _SUBSCRIPTION_COMPATIBILITY_LOCK:
        last = _SUBSCRIPTION_COMPATIBILITY_REPORT_AT.get(report_key)
        if last is not None and interval_s > 0 and now - last < interval_s:
            return
        if report_key in _SUBSCRIPTION_COMPATIBILITY_PENDING:
            return
        if len(_SUBSCRIPTION_COMPATIBILITY_PENDING) >= _SUBSCRIPTION_COMPATIBILITY_MAX_PENDING:
            # Do not mark as reported: a subsequent event can retry after drain.
            return
        if _SUBSCRIPTION_COMPATIBILITY_EXECUTOR is None:
            _SUBSCRIPTION_COMPATIBILITY_EXECUTOR = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="adaos-receiver-diagnostics"
            )
        executor = _SUBSCRIPTION_COMPATIBILITY_EXECUTOR
        _SUBSCRIPTION_COMPATIBILITY_PENDING.add(report_key)
        if len(_SUBSCRIPTION_COMPATIBILITY_REPORT_AT) >= 2048:
            oldest = min(_SUBSCRIPTION_COMPATIBILITY_REPORT_AT, key=_SUBSCRIPTION_COMPATIBILITY_REPORT_AT.get)
            _SUBSCRIPTION_COMPATIBILITY_REPORT_AT.pop(oldest, None)
        _SUBSCRIPTION_COMPATIBILITY_REPORT_AT[report_key] = now
    context = contextvars.copy_context()
    # Never hand thread-affine event/YDoc objects to the diagnostic worker.
    finding = _thread_safe_plain(admission)
    event_type = _subscription_event_type(evt, topic)
    webspace_id = str(payload.get("webspace_id") or "").strip() or None

    def report() -> None:
        try:
            context.run(
                _record_subscription_receiver_policy_missing,
                skill, topic, receiver, finding, event_type, webspace_id,
            )
        finally:
            with _SUBSCRIPTION_COMPATIBILITY_LOCK:
                _SUBSCRIPTION_COMPATIBILITY_PENDING.discard(report_key)

    try:
        return executor.submit(report)
    except RuntimeError:
        with _SUBSCRIPTION_COMPATIBILITY_LOCK:
            _SUBSCRIPTION_COMPATIBILITY_PENDING.discard(report_key)
            _SUBSCRIPTION_COMPATIBILITY_REPORT_AT.pop(report_key, None)
        return None


def _record_subscription_receiver_policy_missing(
    skill: str,
    topic: str,
    receiver: str,
    admission: dict[str, Any],
    event_type: str,
    webspace_id: str | None,
) -> None:
    try:
        try:
            ctx = require_ctx("sdk.core.decorators.receiver_compatibility")
        except Exception:
            ctx = None
        from adaos.services.development_tickets import DevelopmentTicketService

        service = DevelopmentTicketService()
        result = service.report_stream_receiver_compatibility_finding(
            skill_id=skill,
            admission=admission,
            topic=topic,
            event_type=event_type,
            publish_pending_action=True,
            ctx=ctx,
            webspace_id=webspace_id,
        )
        qualification = result.get("qualification") if isinstance(result, dict) else None
        # The report result intentionally exposes the classifier separately;
        # retrieve the authoritative snapshot from the ticket context instead
        # of trusting an event copy.
        ticket = result.get("ticket") if isinstance(result, dict) else None
        ticket_context = (
            dict(dict(ticket.get("metadata") or {}).get("context") or {})
            if isinstance(ticket, dict)
            else {}
        )
        snapshot = dict(ticket_context.get("compatibility_snapshot") or {})
        if (
            ctx is not None
            and isinstance(qualification, dict)
            and qualification.get("automatic_recovery_eligible") is True
            and isinstance(ticket, dict)
        ):
            asyncio.run(
                service.execute_qualified_runtime_recovery(
                    str(ticket.get("ticket_id") or ""),
                    skill_id=skill,
                    qualification=qualification,
                    compatibility_snapshot=snapshot,
                    ctx=ctx,
                )
            )
    except Exception:
        _LOG.warning(
            "failed to record receiver compatibility development ticket skill=%s topic=%s receiver=%s",
            skill,
            topic,
            receiver or "-",
            exc_info=True,
        )


def _load_subscription_activation_policy(skill_name: str | None):
    token = str(skill_name or "").strip()
    if not token or token == "<unknown>":
        return None
    try:
        ctx = require_ctx("sdk.core.decorators.activation_policy")
        return load_skill_activation_policy(ctx.paths.workspace_dir(), token, fallback_to_scan=True)
    except Exception:
        _LOG.debug("failed to load activation policy for skill=%s", token, exc_info=True)
        return None


def _load_subscription_stream_receiver_patterns(skill_name: str | None) -> tuple[str, ...]:
    token = str(skill_name or "").strip()
    if not token or token == "<unknown>" or not _stream_receiver_admission_enabled():
        return ()
    active_patterns = runtime_stream_receiver_patterns(token)
    if active_patterns is not None:
        return active_patterns
    try:
        ctx = require_ctx("sdk.core.decorators.stream_receiver_policy")
        paths = getattr(ctx, "paths", None)
        roots: list[Path] = []
        for attr in ("skills_dir", "dev_skills_dir", "workspace_dir"):
            getter = getattr(paths, attr, None) if paths is not None else None
            if not callable(getter):
                continue
            try:
                roots.append(Path(getter()))
            except Exception:
                continue
        patterns: list[str] = []
        seen: set[str] = set()
        for root in roots:
            for pattern in load_skill_stream_receiver_patterns(root, token):
                if pattern in seen:
                    continue
                seen.add(pattern)
                patterns.append(pattern)
        return tuple(patterns)
    except Exception:
        _LOG.debug("failed to load stream receiver policy for skill=%s", token, exc_info=True)
        return ()


def _admit_skill_activation_policy(policy: Any, skill_name: str | None, topic: str, evt: object) -> dict[str, Any]:
    if not skill_name:
        return {"allowed": True, "governed": False, "reason": "not_a_skill_subscription"}
    admission = subscription_event_admission(policy, evt, topic)
    admission.setdefault("skill", skill_name)
    return admission


def _preview_data_binding_for_subscription(
    evt: object,
    skill_name: str | None,
) -> dict[str, Any] | None:
    """Resolve a Preview data root only from Core-attested stream identity."""

    skill = str(skill_name or "").strip()
    if not skill:
        return None
    payload = _event_payload_dict(evt)
    meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
    payload_webspace = str(payload.get("webspace_id") or meta.get("webspace_id") or "").strip()

    def _log_preview_rejection(reason: str, **fields: Any) -> None:
        values = " ".join(f"{key}={value}" for key, value in fields.items())
        message = (
            "preview data binding skipped reason=%s skill=%s event=%s webspace=%s%s"
        )
        args = (
            reason,
            skill,
            event_type,
            payload_webspace or "-",
            f" {values}" if values else "",
        )
        # A Development Preview relation is expected to be attested.  Losing
        # that identity is a fail-closed isolation event worth surfacing; the
        # same absence on an ordinary workspace remains routine debug noise.
        if payload_webspace.endswith("-dev"):
            _LOG.warning(message, *args)
        else:
            _LOG.debug(message, *args)
    # ``adaos.sdk.data.bus.on`` intentionally gives skill handlers the payload
    # dict rather than the transport envelope.  It preserves envelope identity
    # in reserved metadata, so subscription policies must read that canonical
    # representation as well as a raw DomainEvent.  Looking only at ``evt.type``
    # made every adapted synchronous stream handler miss its verified Builder
    # Preview binding.
    event_type = str(
        getattr(evt, "type", "")
        or meta.get("event_type")
        or (evt.get("type") if isinstance(evt, dict) else "")
        or ""
    ).strip()
    if event_type not in _STREAM_CONTROL_SUBSCRIPTION_TOPICS:
        return None
    authority = (
        meta.get("verified_builder_preview")
        if isinstance(meta.get("verified_builder_preview"), dict)
        else {}
    )
    if authority.get("schema") != "adaos.builder.preview_event_authority.v1":
        _log_preview_rejection("missing_attestation")
        return None
    webspace_id = str(authority.get("webspace_id") or "").strip()
    scenario_id = str(authority.get("scenario_id") or "").strip()
    if not webspace_id or not scenario_id:
        _log_preview_rejection(
            "incomplete_attestation",
            attested_webspace=webspace_id or "-",
            attested_scenario=scenario_id or "-",
        )
        return None

    from adaos.services.workspaces.relations import (
        BUILDER_PROJECT_PREVIEW,
        WebspaceRelationshipRegistry,
    )

    relation = WebspaceRelationshipRegistry.from_context().get_incoming(webspace_id)
    if relation is None or relation.purpose != BUILDER_PROJECT_PREVIEW:
        _log_preview_rejection("missing_preview_relation")
        return None
    if (
        str(authority.get("relation_id") or "") != relation.relation_id
        or int(authority.get("relation_generation") or 0) != int(relation.generation)
        or str(authority.get("source_webspace_id") or "")
        != relation.source_webspace_id
    ):
        _log_preview_rejection(
            "stale_attestation",
            attested_relation=authority.get("relation_id") or "-",
            current_relation=relation.relation_id,
            attested_generation=authority.get("relation_generation") or 0,
            current_generation=relation.generation,
        )
        return None
    relation_scenario = str(relation.metadata.get("scenario_id") or "").strip()
    try:
        from adaos.services.yjs.gateway_ws import _authoritative_current_scenario

        active_scenario = str(_authoritative_current_scenario(webspace_id) or "").strip()
    except Exception:
        active_scenario = ""
    verified_scenario = active_scenario or relation_scenario
    if not verified_scenario or verified_scenario != scenario_id:
        _log_preview_rejection(
            "scenario_mismatch",
            attested_scenario=scenario_id,
            active_scenario=active_scenario or "-",
            relation_scenario=relation_scenario or "-",
        )
        return None

    from adaos.services.builder.dev_dependencies import resolve_preview_data_binding

    binding = resolve_preview_data_binding(
        require_ctx("sdk.core.decorators.preview_data_binding"),
        scenario_id=verified_scenario,
        webspace_id=webspace_id,
        skill_name=skill,
    )
    if not binding:
        _LOG.warning(
            "attested preview data binding unresolved skill=%s event=%s webspace=%s scenario=%s",
            skill,
            event_type,
            webspace_id,
            verified_scenario,
        )
        return None
    if not bool(binding.get("ready")):
        raise RuntimeError(
            f"preview_data_profile_unavailable:{binding.get('profile_id') or 'unknown'}"
        )
    if str(binding.get("read_policy") or "none") == "none":
        raise PermissionError(
            f"preview_data_profile_read_denied:{binding.get('profile_id') or 'unknown'}"
        )
    if not str(binding.get("_data_root") or "").strip():
        raise RuntimeError(
            f"preview_data_source_unavailable:{binding.get('profile_id') or 'unknown'}"
        )
    _LOG.info(
        "preview data binding selected skill=%s event=%s webspace=%s scenario=%s profile=%s mode=%s generation=%s",
        skill,
        event_type,
        webspace_id,
        verified_scenario,
        binding.get("profile_id"),
        binding.get("mode"),
        binding.get("selection_generation"),
    )
    return binding


def subscribe(
    topic: str,
    *,
    receivers: Iterable[str] | str | None = None,
    replay_latest: bool = False,
):
    """Регистрирует обработчик; фактическая подписка делает register_subscriptions()."""

    raw_patterns = (receivers,) if isinstance(receivers, str) else tuple(receivers or ())
    receiver_patterns = tuple(
        dict.fromkeys(str(pattern or "").strip() for pattern in raw_patterns if str(pattern or "").strip())
    )

    def deco(fn: Callable):
        if receiver_patterns:
            setattr(fn, "_adaos_receiver_patterns", receiver_patterns)
        if replay_latest:
            replay_topics = set(getattr(fn, "_adaos_replay_latest_topics", ()) or ())
            replay_topics.add(str(topic or "").strip())
            setattr(fn, "_adaos_replay_latest_topics", frozenset(replay_topics))
        subscriptions.append((topic, fn))
        return fn

    return deco


def _subscription_is_current(skill_name: Optional[str], generation: int | None) -> bool:
    if not skill_name or generation is None:
        return True
    return generation == int(_SKILL_SUBSCRIPTION_GENERATIONS.get(skill_name) or generation)


def _registry_snapshot() -> dict[str, Any]:
    return {
        "subscriptions": list(subscriptions),
        "tools_registry": {module: dict(entries) for module, entries in tools_registry.items()},
        "tools_meta": dict(tools_meta),
        "event_payloads": dict(event_payloads),
        "emits_map": {qualname: set(topics) for qualname, topics in emits_map.items()},
    }


def _restore_registry_snapshot(snapshot: dict[str, Any]) -> None:
    subscriptions[:] = list(snapshot.get("subscriptions") or [])

    tools_registry.clear()
    for module, entries in dict(snapshot.get("tools_registry") or {}).items():
        tools_registry[str(module)] = dict(entries or {})

    tools_meta.clear()
    tools_meta.update(dict(snapshot.get("tools_meta") or {}))

    event_payloads.clear()
    event_payloads.update(dict(snapshot.get("event_payloads") or {}))

    emits_map.clear()
    for qualname, topics in dict(snapshot.get("emits_map") or {}).items():
        emits_map[str(qualname)] = set(topics or set())


def retire_module_declarations(module_names: Iterable[str]) -> dict[str, int]:
    """Remove declarations owned by superseded imported handler modules."""
    targets = {str(name or "").strip() for name in module_names if str(name or "").strip()}
    if not targets:
        return {"modules": 0, "subscriptions": 0, "tools": 0, "metadata": 0, "emits": 0}

    subscriptions_before = len(subscriptions)
    subscriptions[:] = [
        (topic, fn)
        for topic, fn in subscriptions
        if str(getattr(fn, "__module__", "") or "") not in targets
    ]
    removed_tools = sum(len(tools_registry.get(module) or {}) for module in targets)
    for module in targets:
        tools_registry.pop(module, None)

    metadata_keys = [
        key
        for key in tools_meta
        if any(key == module or key.startswith(f"{module}.") for module in targets)
    ]
    emit_keys = [
        key
        for key in emits_map
        if any(key == module or key.startswith(f"{module}.") for module in targets)
    ]
    for key in metadata_keys:
        tools_meta.pop(key, None)
    for key in emit_keys:
        emits_map.pop(key, None)
    return {
        "modules": len(targets),
        "subscriptions": subscriptions_before - len(subscriptions),
        "tools": removed_tools,
        "metadata": len(metadata_keys),
        "emits": len(emit_keys),
    }


def _compact_subscription_registry_for_skills(skill_names: Iterable[str]) -> tuple[int, int]:
    targets = {str(item or "").strip() for item in (skill_names or []) if str(item or "").strip()}
    if not targets:
        return len(subscriptions), len(subscriptions)

    before = len(subscriptions)
    kept: list[tuple[int, str, Callable]] = []
    latest: dict[tuple[str, str], tuple[int, str, Callable]] = {}
    for idx, (topic, fn) in enumerate(list(subscriptions)):
        skill_name = _infer_skill_name(fn)
        if skill_name and skill_name in targets:
            latest[(skill_name, str(topic))] = (idx, topic, fn)
        else:
            kept.append((idx, topic, fn))

    compacted = [
        (topic, fn)
        for _idx, topic, fn in sorted([*kept, *latest.values()], key=lambda item: item[0])
    ]
    if len(compacted) != before:
        subscriptions[:] = compacted
    return before, len(compacted)


def _remove_registered_skill_bus_handlers(skill_names: Iterable[str]) -> int:
    targets = {str(item or "").strip() for item in (skill_names or []) if str(item or "").strip()}
    if not targets:
        return 0

    tracked = sum(len(_REGISTERED_SKILL_SUBSCRIPTIONS.get(skill) or []) for skill in targets)
    removed = 0
    try:
        ctx = require_ctx("sdk.core.decorators.register_subscriptions")
        bus = getattr(ctx, "bus", None)
    except Exception:
        bus = None

    if bus is not None:
        unsubscribe_matching = getattr(bus, "unsubscribe_matching", None)
        if callable(unsubscribe_matching):
            try:
                removed = int(
                    unsubscribe_matching(
                        lambda _prefix, handler: str(getattr(handler, "_adaos_skill", "") or "") in targets
                    )
                    or 0
                )
            except Exception:
                _LOG.warning(
                    "failed to remove previous skill subscriptions with matcher skills=%s",
                    ",".join(sorted(targets)),
                    exc_info=True,
                )
        else:
            unsubscribe = getattr(bus, "unsubscribe", None)
            if callable(unsubscribe):
                for skill in targets:
                    for topic, handler in _REGISTERED_SKILL_SUBSCRIPTIONS.get(skill) or []:
                        try:
                            if unsubscribe(topic, handler):
                                removed += 1
                        except Exception:
                            _LOG.warning(
                                "failed to unsubscribe previous skill handler skill=%s topic=%s",
                                skill,
                                topic,
                                exc_info=True,
                            )

    for skill in targets:
        _REGISTERED_SKILL_SUBSCRIPTIONS.pop(skill, None)

    if tracked or removed:
        _LOG.info(
            "skill subscriptions replaced skills=%s tracked_handlers=%d removed_bus_handlers=%d",
            ",".join(sorted(targets)),
            tracked,
            removed,
        )
    return removed


def deactivate_skill_subscriptions(skill_names: Iterable[str]) -> dict[str, Any]:
    """Invalidate and remove in-process handlers while preserving reload declarations."""
    targets = {str(item or "").strip() for item in (skill_names or []) if str(item or "").strip()}
    if not targets:
        return {"skills": [], "removed_handlers": 0}
    for skill_name in targets:
        _SKILL_SUBSCRIPTION_GENERATIONS[skill_name] = int(
            _SKILL_SUBSCRIPTION_GENERATIONS.get(skill_name) or 0
        ) + 1
    removed = _remove_registered_skill_bus_handlers(targets)
    _LOG.warning(
        "deactivated skill subscriptions removed skills=%s removed_bus_handlers=%d",
        ",".join(sorted(targets)),
        removed,
    )
    return {"skills": sorted(targets), "removed_handlers": removed}


def _target_subscription_entries(skill_names: Iterable[str] | None) -> list[Tuple[str, Callable]]:
    targets = {str(item or "").strip() for item in (skill_names or []) if str(item or "").strip()}
    if not targets:
        return list(subscriptions)
    latest: dict[tuple[str, str], tuple[int, str, Callable]] = {}
    for idx, (topic, fn) in enumerate(subscriptions):
        skill_name = _infer_skill_name(fn)
        if not skill_name or skill_name not in targets:
            continue
        latest[(skill_name, topic)] = (idx, topic, fn)
    return [(topic, fn) for idx, topic, fn in sorted(latest.values(), key=lambda item: item[0])]


async def register_subscriptions(
    *,
    skill_names: Iterable[str] | None = None,
    force: bool = False,
):
    """Подписать все функции, помеченные @subscribe, на bus (однократно)."""
    global _registered
    target_skills = {str(item or "").strip() for item in (skill_names or []) if str(item or "").strip()}
    if _registered and not force and not target_skills:
        return
    if target_skills:
        for skill_name in target_skills:
            _SKILL_SUBSCRIPTION_GENERATIONS[skill_name] = int(
                _SKILL_SUBSCRIPTION_GENERATIONS.get(skill_name) or 0
            ) + 1
        removed_handlers = _remove_registered_skill_bus_handlers(target_skills)
        registry_before, registry_after = _compact_subscription_registry_for_skills(target_skills)
        if registry_after != registry_before:
            _LOG.warning(
                "stale skill subscription registry entries pruned skills=%s before=%d after=%d removed_bus_handlers=%d",
                ",".join(sorted(target_skills)),
                registry_before,
                registry_after,
                removed_handlers,
            )
    skill_topic_handlers: Dict[str, Dict[str, str]] = {}
    skill_summaries: Dict[str, list[tuple[str, str]]] = {}
    activation_policy_by_skill: Dict[str, Any] = {}
    receiver_patterns_by_source: Dict[tuple[str, Path | None], tuple[str, ...]] = {}

    for topic, fn in _target_subscription_entries(target_skills):
        skill_name = _infer_skill_name(fn)
        generation: int | None = None
        activation_policy: Any = None
        receiver_patterns: tuple[str, ...] = ()
        if skill_name:
            generation = int(_SKILL_SUBSCRIPTION_GENERATIONS.setdefault(skill_name, 1))
            if skill_name not in activation_policy_by_skill:
                activation_policy_by_skill[skill_name] = await asyncio.to_thread(
                    _load_subscription_activation_policy,
                    skill_name,
                )
            activation_policy = activation_policy_by_skill.get(skill_name)
            source = _loaded_skill_root(fn, skill_name)
            source_key = skill_name, source
            if source_key not in receiver_patterns_by_source:
                declaration = runtime_skill_declarations_snapshot(skill_name, artifact_root=source) if source else {}
                if declaration and _stream_receiver_admission_enabled():
                    patterns = tuple(declaration.get("receiver_patterns") or ())
                else:
                    patterns = await asyncio.to_thread(_load_subscription_stream_receiver_patterns, skill_name)
                receiver_patterns_by_source[source_key] = patterns
            receiver_patterns = receiver_patterns_by_source[source_key]
        explicit_receiver_patterns = tuple(getattr(fn, "_adaos_receiver_patterns", ()) or ())
        if explicit_receiver_patterns:
            receiver_patterns = tuple(dict.fromkeys((*receiver_patterns, *explicit_receiver_patterns)))

        if skill_name:
            handlers_for_skill = skill_topic_handlers.setdefault(skill_name, {})
            if topic in handlers_for_skill:
                _LOG.warning(
                    "duplicate subscription skipped skill=%s topic=%s handler=%s existing=%s",
                    skill_name,
                    topic,
                    f"{fn.__module__}.{fn.__name__}",
                    handlers_for_skill[topic],
                )
                continue
            handlers_for_skill[topic] = f"{fn.__module__}.{fn.__name__}"

        if inspect.iscoroutinefunction(fn):

            async def _wrap(
                evt,
                _fn=fn,
                _skill=skill_name,
                _topic=topic,
                _generation=generation,
                _activation_policy=activation_policy,
                _receiver_patterns=receiver_patterns,
            ):
                if not _subscription_is_current(_skill, _generation):
                    return None
                if _skill and not _skill_event_targets_this_node(evt):
                    return None
                receiver_admission = stream_receiver_event_admission(_receiver_patterns, evt, _topic)
                _report_subscription_receiver_policy_missing(_skill, _topic, evt, receiver_admission)
                if not receiver_admission.get("allowed", True):
                    if _skill:
                        _log_subscription_receiver_denied(_skill, _topic, receiver_admission)
                    return None
                activation_admission = _admit_skill_activation_policy(_activation_policy, _skill, _topic, evt)
                if not activation_admission.get("allowed", True):
                    if _skill:
                        _log_subscription_activation_denied(_skill, _topic, activation_admission)
                    return None
                admission = _admit_skill_subscription_yjs_work(_skill, _topic, evt)
                if not admission.get("allowed", True):
                    if _skill:
                        _log_subscription_denied(_skill, _topic, admission)
                    return None
                if _skill and admission.get("critical_control_plane") and not admission.get("owner_guard_allowed", True):
                    _log_subscription_critical_bypass(_skill, _topic, admission)
                pushed = _maybe_push_skill(_fn, _skill)
                try:
                    async def _call_async_handler():
                        from adaos.sdk.data.preview_binding import (
                            _bind_preview_data_binding,
                        )

                        preview_binding = await asyncio.to_thread(
                            _preview_data_binding_for_subscription,
                            evt,
                            _skill,
                        )
                        payload = getattr(evt, "payload", None) if hasattr(evt, "payload") else None
                        meta = payload.get("_meta") if isinstance(payload, dict) else None
                        with _bind_preview_data_binding(preview_binding):
                            if isinstance(meta, dict):
                                with io_meta(meta):
                                    return await _fn(evt)
                            return await _fn(evt)

                    from adaos.services.skill.subscription_execution import run_async_subscription

                    return await run_async_subscription(
                        _call_async_handler,
                        skill=_skill or "<unknown>",
                        topic=_topic,
                        handler=f"{_fn.__module__}.{_fn.__name__}",
                    )
                finally:
                    if pushed:
                        clear_current_skill()

        else:

            async def _wrap(
                evt,
                _fn=fn,
                _skill=skill_name,
                _topic=topic,
                _generation=generation,
                _activation_policy=activation_policy,
                _receiver_patterns=receiver_patterns,
            ):
                if not _subscription_is_current(_skill, _generation):
                    return None
                if _skill and not _skill_event_targets_this_node(evt):
                    return None
                receiver_admission = stream_receiver_event_admission(_receiver_patterns, evt, _topic)
                _report_subscription_receiver_policy_missing(_skill, _topic, evt, receiver_admission)
                if not receiver_admission.get("allowed", True):
                    if _skill:
                        _log_subscription_receiver_denied(_skill, _topic, receiver_admission)
                    return None
                activation_admission = _admit_skill_activation_policy(_activation_policy, _skill, _topic, evt)
                if not activation_admission.get("allowed", True):
                    if _skill:
                        _log_subscription_activation_denied(_skill, _topic, activation_admission)
                    return None
                admission = _admit_skill_subscription_yjs_work(_skill, _topic, evt)
                if not admission.get("allowed", True):
                    if _skill:
                        _log_subscription_denied(_skill, _topic, admission)
                    return None
                if _skill and admission.get("critical_control_plane") and not admission.get("owner_guard_allowed", True):
                    _log_subscription_critical_bypass(_skill, _topic, admission)
                pushed = _maybe_push_skill(_fn, _skill)
                try:
                    def _call_sync_handler():
                        from adaos.sdk.data.preview_binding import (
                            _bind_preview_data_binding,
                        )

                        preview_binding = _preview_data_binding_for_subscription(
                            evt, _skill
                        )
                        payload = getattr(evt, "payload", None) if hasattr(evt, "payload") else None
                        meta = payload.get("_meta") if isinstance(payload, dict) else None
                        with _bind_preview_data_binding(preview_binding):
                            if isinstance(meta, dict):
                                with io_meta(meta):
                                    return _fn(evt)
                            return _fn(evt)

                    if _run_sync_subscription_in_thread(_topic, skill_name=_skill):
                        safe_evt = _thread_safe_subscription_event(evt)

                        def _call_thread_safe_sync_handler():
                            from adaos.sdk.data.preview_binding import (
                                _bind_preview_data_binding,
                            )

                            preview_binding = _preview_data_binding_for_subscription(
                                safe_evt, _skill
                            )
                            payload = getattr(safe_evt, "payload", None) if hasattr(safe_evt, "payload") else None
                            meta = payload.get("_meta") if isinstance(payload, dict) else None
                            with _bind_preview_data_binding(preview_binding):
                                if isinstance(meta, dict):
                                    with io_meta(meta):
                                        return _fn(safe_evt)
                                return _fn(safe_evt)

                        from adaos.services.skill.subscription_execution import run_sync_subscription

                        return await run_sync_subscription(
                            _call_thread_safe_sync_handler,
                            skill=_skill or "<unknown>",
                            topic=_topic,
                            handler=f"{_fn.__module__}.{_fn.__name__}",
                        )
                    return _call_sync_handler()
                finally:
                    if pushed:
                        clear_current_skill()

        # Attach debug metadata so the core event bus can log slow handlers
        handler_name = f"{fn.__module__}.{fn.__name__}"
        setattr(_wrap, "_adaos_skill", skill_name or "<unknown>")
        setattr(_wrap, "_adaos_topic", topic)
        setattr(_wrap, "_adaos_handler", handler_name)
        setattr(_wrap, "_adaos_generation", generation)
        if receiver_patterns:
            def _event_filter(
                evt,
                _receiver_patterns=receiver_patterns,
                _topic=topic,
                _skill=skill_name,
            ) -> bool:
                admission = stream_receiver_event_admission(_receiver_patterns, evt, _topic)
                allowed = bool(admission.get("allowed", True))
                if not allowed and _skill:
                    _log_subscription_receiver_denied(_skill, _topic, admission)
                return allowed

            setattr(_wrap, "_adaos_event_filter", _event_filter)
        skill_key = skill_name or "<unknown>"
        skill_summaries.setdefault(skill_key, []).append((topic, fn.__name__))
        registered_handler = await on(topic, _wrap)
        if skill_name:
            _REGISTERED_SKILL_SUBSCRIPTIONS.setdefault(skill_name, []).append(
                (topic, registered_handler if callable(registered_handler) else _wrap)
            )
        replay_topics = set(getattr(fn, "_adaos_replay_latest_topics", ()) or ())
        if topic in replay_topics and callable(registered_handler):
            try:
                from adaos.sdk.data.bus import latest_event

                retained = latest_event(topic)
                if retained is not None:
                    replay_result = registered_handler(retained)
                    if inspect.isawaitable(replay_result):
                        await replay_result
            except Exception:
                _LOG.warning(
                    "failed to replay retained subscription handler=%s topic=%s",
                    handler_name,
                    topic,
                    exc_info=True,
                )
        try:
            await emit(
                "skill.subscription.registered",
                {"topic": topic, "handler": handler_name},
                source="sdk.core.decorators",
            )
        except Exception:
            _LOG.warning(
                "failed to emit subscription event handler=%s topic=%s",
                handler_name,
                topic,
                exc_info=True,
            )
    for skill, entries in sorted(skill_summaries.items()):
        summary = ", ".join(f"{topic}: {handler}" for topic, handler in entries)
        _LOG.info(
            "skill=%s subscriptions=[%s]%s",
            skill,
            summary,
            _subscription_policy_log_suffix(activation_policy_by_skill.get(skill)),
        )

    if not target_skills:
        _registered = True


def tool(
    public_name: Optional[str] | Callable = None,
    *,
    summary: str = "",
    stability: str = "experimental",
    idempotent: Optional[bool] = None,
    side_effects: Optional[str] = None,
    approval_scope: Optional[dict] = None,
    examples: Optional[list[str]] = None,
    since: Optional[str] = None,
    version: Optional[str] = None,
    input_schema: Optional[dict] = None,
    output_schema: Optional[dict] = None,
    permissions: Optional[list[str]] = None,
    effects: Optional[list[str]] = None,
    errors: Optional[list[str]] = None,
    boundedness: Optional[dict] = None,
    pagination: Optional[dict] = None,
    deprecated: bool = False,
    removed_in: Optional[str] = None,
    replacement: Optional[str] = None,
    migration_recipe: Optional[str] = None,
):
    """Маркер инструмента с публичным именем и метаданными."""

    def deco(fn: Callable):
        name = fn.__name__ if callable(public_name) else (public_name or fn.__name__)
        mod = fn.__module__
        tools_registry.setdefault(mod, {})[name] = fn
        qn = f"{mod}.{fn.__name__}"
        tools_meta[qn] = {
            "public_name": name,
            "summary": summary,
            "stability": stability,
            "idempotent": idempotent,
            "side_effects": side_effects,
            "approval_scope": approval_scope,
            "examples": (examples or []),
            "since": since,
            "version": version,
            "input_schema": input_schema,
            "output_schema": output_schema,
            "permissions": list(permissions or []),
            "effects": list(effects or ([side_effects] if side_effects else [])),
            "errors": list(errors or []),
            "boundedness": dict(boundedness or {}),
            "pagination": dict(pagination or {}),
            "deprecated": bool(deprecated),
            "removed_in": removed_in,
            "replacement": replacement,
            "migration_recipe": migration_recipe,
        }
        return fn

    if callable(public_name):
        return deco(public_name)

    return deco


def event_payload(topic: str, schema: dict):
    """Опишите форму payload для события (для экспорта)."""
    event_payloads[topic] = schema
    return lambda fn: fn


def emits(*topics: str):
    """Пометьте функцию как публикующую события (для карты событий)."""

    def _wrap(fn: Callable):
        qn = f"{fn.__module__}.{fn.__name__}"
        emits_map.setdefault(qn, set()).update(topics)
        return fn

    return _wrap


def resolve_tool(module_name: str, public_name: str) -> Callable | None:
    """Вернуть callable по публичному имени инструмента из модуля."""
    return (tools_registry.get(module_name) or {}).get(public_name)



def _infer_skill_name(fn: Callable) -> Optional[str]:
    """Infer the owning skill from a handler path such as ``handlers/main.py``."""
    try:
        path = Path(inspect.getfile(fn))
    except Exception:
        return None
    parts = list(path.parts)
    for idx in range(len(parts) - 1, -1, -1):
        part = parts[idx]
        if part == "skills" and idx + 1 < len(parts):
            nxt = parts[idx + 1]
            if nxt == ".runtime" and idx + 2 < len(parts):
                return parts[idx + 2]
            return nxt
    return None


def _maybe_push_skill(fn: Callable, skill_name: Optional[str]) -> bool:
    """Bind an already imported handler to its skill without hot-path I/O."""
    if not skill_name:
        return False

    try:
        ctx = require_ctx("sdk.data.skill_memory")
        skill_root = _loaded_skill_root(fn, skill_name)
        if skill_root is None:
            return False
        skill_ctx = getattr(ctx, "skill_ctx", None)
        if not skill_ctx:
            return False
        bind_loaded = getattr(skill_ctx, "set_loaded", None)
        if not callable(bind_loaded):
            return False
        log_paths = _loaded_skill_log_paths(ctx, skill_name)
        return bool(bind_loaded(skill_name, skill_root, **log_paths))
    except SdkRuntimeNotInitialized:
        _LOG.debug("AgentContext not available when setting skill=%s", skill_name)
    except Exception:
        _LOG.debug("loaded skill_ctx binding failed for %s", skill_name, exc_info=True)
    return False


def _loaded_skill_root(fn: Callable, skill_name: str) -> Path | None:
    try:
        handler_path = Path(inspect.getfile(fn))
    except Exception:
        return None
    parts = list(handler_path.parts)
    token = str(skill_name or "").strip().casefold()
    for idx in range(len(parts) - 2, -1, -1):
        if parts[idx].casefold() != "skills":
            continue
        candidate = parts[idx + 1]
        if candidate.casefold() == token:
            return Path(*parts[: idx + 2])
    return None


def _loaded_skill_log_paths(ctx: object, skill_name: str) -> dict[str, Path]:
    paths = getattr(ctx, "paths", None)
    base = getattr(paths, "base", None)
    if base is None:
        return {}
    logs_dir = Path(base) / "logs"
    raw_token = str(skill_name or "").strip()
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_token).strip(".") or "unknown"
    return {
        "logs_dir": logs_dir,
        "service_log_path": logs_dir / f"service.{token}.log",
        "runtime_log_path": logs_dir / f"service.{token}.runtime.log",
        "ui_diagnostics_log_path": logs_dir / f"service.{token}.ui_runtime.log",
    }


def _subscription_policy_log_suffix(policy: Any) -> str:
    if policy is None:
        return ""
    strategy = subscription_strategy_for_policy(policy)
    return f" activation={policy.mode} subscription_strategy={strategy}"


def _subscription_log_suffix(skill_name: str) -> str:
    token = str(skill_name or "").strip()
    if not token or token == "<unknown>":
        return ""
    try:
        ctx = require_ctx("sdk.core.decorators.subscription_summary")
        policy = load_skill_activation_policy(ctx.paths.workspace_dir(), token, fallback_to_scan=True)
    except Exception:
        return ""
    return _subscription_policy_log_suffix(policy)
