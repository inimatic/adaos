"""Hub lifecycle notices for the local General chat timeline."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping

from adaos.domain import Event
from adaos.services import conversation_store


HUB_LIFECYCLE_TOPICS = (
    "sys.ready",
    "subnet.stopping",
    "subnet.stopped",
    "core.update.status",
    "node.status",
)
HUB_LIFECYCLE_OWNER = "system:hub-lifecycle"

_UPDATE_MESSAGES = {
    "countdown": "Обновление Hub запланировано.",
    "running": "Hub обновляется.",
    "succeeded": "Обновление Hub завершено.",
    "failed": "Обновление Hub завершилось с ошибкой.",
    "rolled_back": "Hub вернулся к предыдущей версии.",
    "cancelled": "Обновление Hub отменено.",
    "expired": "Срок ожидания обновления Hub истёк.",
}


def hub_lifecycle_conversation_id(subnet_id: str) -> str:
    return f"conv.system.hub_lifecycle.{subnet_id}"


def hub_lifecycle_notice(
    event: Event, *, runtime_id: str, restarted: bool
) -> tuple[str, str, float] | None:
    payload = event.payload
    if not isinstance(payload, Mapping):
        return None
    if event.type == "sys.ready" and event.source in {"lifecycle", "lifecycle.promotion"}:
        text = "Hub перезапущен." if restarted or payload.get("promoted") else "Hub запущен."
        return f"{runtime_id}:ready", text, event.ts
    if event.type in {"subnet.stopping", "subnet.stopped"} and event.source == "api":
        if event.type == "subnet.stopped":
            text = "Hub остановлен."
        elif "restart" in str(payload.get("reason") or "").lower():
            text = "Hub перезапускается."
        else:
            text = "Hub останавливается."
        return f"{runtime_id}:{event.type}", text, event.ts

    if event.type == "node.status" and event.source == "lifecycle":
        runtime = payload.get("runtime")
        supervisor = runtime.get("supervisor_runtime") if isinstance(runtime, Mapping) else None
        if not isinstance(supervisor, Mapping) or not supervisor.get("available"):
            return None
        status = supervisor.get("status")
        attempt = supervisor.get("attempt")
    elif event.type == "core.update.status" and event.source in {"core.update", "lifecycle"}:
        status = payload
        attempt = None
    else:
        return None
    if not isinstance(status, Mapping):
        return None
    state = str(status.get("state") or "")
    phase = str(status.get("phase") or "")
    if state in {"preparing", "draining", "stopping", "restarting", "applying", "validated"} or (
        state == "succeeded" and phase in {"apply", "launch", "shutdown", "root_promoted"}
    ):
        state = "running"
    text = _UPDATE_MESSAGES.get(state)
    if not text:
        return None
    try:
        updated_at = float(status.get("updated_at") or event.ts)
    except (TypeError, ValueError):
        updated_at = event.ts
    requested_at = attempt.get("requested_at") if isinstance(attempt, Mapping) else None
    update_id = status.get("operation_id") or requested_at or status.get("started_at") or updated_at
    return f"update:{update_id}:{state}", text, updated_at


def append_hub_lifecycle_notice(conversation_id: str, key: str, text: str, ts: float) -> bool:
    identity = hashlib.sha256(f"{conversation_id}:{key}".encode()).hexdigest()
    conversation_store.upsert_conversation(
        conversation_id=conversation_id,
        webspace_id=conversation_id,
        owner=HUB_LIFECYCLE_OWNER,
        kind="system",
        title="Hub",
    )
    return conversation_store.append_message(
        conversation_id=conversation_id,
        webspace_id=conversation_id,
        channel_id="general",
        owner=HUB_LIFECYCLE_OWNER,
        role="system",
        text=text,
        payload={"id": f"m.hub.lifecycle.{identity}", "active_agent_label": "Hub"},
        actor_id=HUB_LIFECYCLE_OWNER,
        actor_label="Hub",
        route_id="hub.lifecycle",
        idempotency_key=key,
        ts=ts,
    ) is not None
