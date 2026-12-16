"""Post-readiness and registry-event runtime for Application auto updates."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
import hashlib
from collections.abc import Mapping
from typing import Any

from adaos.domain import Event
from adaos.domain.application import utc_now
from adaos.sdk.core.decorators import subscribe
from adaos.services.agent_context import get_ctx
from adaos.services.applications.materialization import recover_materialization_requests
from adaos.services.runtime_lifecycle import is_accepting_new_work
from adaos.services.workspace_sync import sync_workspace_sparse_to_registry


_LOG = logging.getLogger("adaos.applications.auto_update")
_TASK: asyncio.Task[Any] | None = None
_PENDING_TRIGGER: tuple[str, dict | None] | None = None


def _updated_application_ids(result: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(result, Mapping):
        return set()
    application_ids: set[str] = set()
    for outcome in result.get("outcomes") or ():
        if not isinstance(outcome, Mapping) or outcome.get("status") != "succeeded":
            continue
        application_id = str(outcome.get("application_id") or "").strip()
        if application_id:
            application_ids.add(application_id)
        operation_result = outcome.get("result")
        if not isinstance(operation_result, Mapping):
            continue
        for rebound in operation_result.get("shared_dependency_rebindings") or ():
            if not isinstance(rebound, Mapping):
                continue
            application_id = str(rebound.get("application_id") or "").strip()
            if application_id:
                application_ids.add(application_id)
    return application_ids


def _publish_contribution_notification(result: dict[str, Any]) -> None:
    outcomes = [
        item
        for item in result.get("outcomes") or []
        if isinstance(item, dict) and item.get("status") == "succeeded"
    ]
    if not outcomes:
        return
    report_ids = {
        str(report_id).strip()
        for item in outcomes
        for report_id in item.get("addresses_report_ids") or []
        if str(report_id).strip()
    }
    local_report_ids: set[str] = set()
    if report_ids:
        try:
            from adaos.services.applications import get_development_report_service

            reports = get_development_report_service()
            reports.receive(limit=100)
            local_report_ids = {
                report_id for report_id in report_ids if reports.get_report(report_id)
            }
        except Exception:
            _LOG.debug("failed to reconcile addressed Development Reports", exc_info=True)
    app_ids = [str(item.get("application_id") or "").strip() for item in outcomes]
    app_ids = [item for item in app_ids if item]
    updated = ", ".join(app_ids[:4]) or str(len(outcomes))
    contribution_count = len(local_report_ids)
    message = f"Обновлено: {updated}."
    if contribution_count:
        message += (
            f" Учтено ваших пожеланий: {contribution_count}. "
            "Благодарим за вклад в развитие."
        )
    from adaos.services.platform_notifications import append_platform_notification

    fingerprint = hashlib.sha256(
        "\0".join(
            [
                str(result.get("run_id") or ""),
                *sorted(app_ids),
                *sorted(local_report_ids),
            ]
        ).encode("utf-8")
    ).hexdigest()[:20]
    ctx = get_ctx()
    append_platform_notification(
        webspace_id=str(result.get("webspace_id") or "desktop"),
        item={
            "id": f"notification:application-update:{fingerprint}",
            "level": "success",
            "message": message,
            "source": "applications.auto_update",
            "code": "applications_updated",
            "target_kind": "applications",
            "details": {
                "application_ids": app_ids,
                "addressed_report_ids": sorted(local_report_ids),
                "contribution_count": contribution_count,
            },
            "ts": result.get("updated_at") or time.time(),
        },
        bus=ctx.bus,
    )


def _startup_delay_s() -> float:
    try:
        value = float(os.getenv("ADAOS_APPLICATION_AUTO_UPDATE_DELAY_S", "2.0"))
    except Exception:
        value = 2.0
    return max(0.0, min(value, 300.0))


async def _sync_once(trigger: str, notice: dict | None) -> bool:
    ctx = get_ctx()
    stopped = threading.Event()
    try:
        result = await asyncio.to_thread(
            sync_workspace_sparse_to_registry, ctx, trigger=trigger, registry_notice=notice,
            preserve_dirty_development=True, stop_requested=lambda: stopped.is_set() or not is_accepting_new_work(),
        )
    except asyncio.CancelledError:
        stopped.set()
        raise
    auto_update = result.get("application_auto_update") if isinstance(result, dict) else None
    if (isinstance(result, dict) and result.get("deferred")
            or isinstance(auto_update, dict) and auto_update.get("status") == "deferred"):
        # Preserve the coalesced verified notice. No source scan or completion
        # notification is required while resource admission is closed.
        return False
    if isinstance(auto_update, dict):
        reconciled = await asyncio.to_thread(recover_materialization_requests, ctx,
                                             application_ids=_updated_application_ids(auto_update))
        auto_update["materialization_reconcile"] = reconciled
        result["post_application_materialization"] = reconciled
        _publish_contribution_notification(auto_update)
    ctx.bus.publish(Event(type="applications.auto_update.completed", payload={
        "trigger": trigger, "workspace_sync_ok": bool(isinstance(result, dict) and result.get("ok")),
        "result": auto_update if isinstance(auto_update, dict) else {},
        **({"registry_notice": notice} if notice else {}),
    }, source="applications.auto_update_runtime", ts=time.time()))
    return True


async def _wait_for_admission() -> None:
    await asyncio.sleep(2.0)


async def _run_updates(trigger: str, notice: dict | None = None) -> None:
    global _PENDING_TRIGGER, _TASK
    try:
        if trigger == "sys.ready":
            await asyncio.sleep(_startup_delay_s())
        while is_accepting_new_work():
            completed = True
            try:
                completed = await _sync_once(trigger, notice)
            except Exception:
                _LOG.warning("Application registry synchronization failed trigger=%s", trigger, exc_info=True)
            if not completed:
                if not is_accepting_new_work():
                    break
                await _wait_for_admission()
                pending, _PENDING_TRIGGER = _PENDING_TRIGGER, None
                # A generic wakeup cannot erase a verified, deferred revision;
                # a newer verified notice replaces the previous work.
                if pending is not None and (pending[1] is not None or notice is None):
                    trigger, notice = pending
                continue
            if _PENDING_TRIGGER is None:
                break
            trigger, notice = _PENDING_TRIGGER
            _PENDING_TRIGGER = None
    finally:
        _TASK = None
        if not is_accepting_new_work():
            _PENDING_TRIGGER = None


def request_application_registry_sync(trigger: str, *, registry_notice: dict | None = None) -> bool:
    """Coalesce update notices without delaying the event publisher."""

    global _PENDING_TRIGGER, _TASK
    token = str(trigger or "registry_event").strip() or "registry_event"
    if _TASK is not None and not _TASK.done():
        # A generic wakeup cannot erase a verified revision awaiting reconciliation.
        if registry_notice or _PENDING_TRIGGER is None or _PENDING_TRIGGER[1] is None:
            _PENDING_TRIGGER = (token, registry_notice)
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _LOG.debug("Application registry sync ignored without a running event loop")
        return False
    _TASK = loop.create_task(
        _run_updates(token, registry_notice),
        name="application-registry-auto-update",
    )
    return True


@subscribe("sys.ready")
async def on_runtime_ready(_event: Any) -> None:
    request_application_registry_sync("sys.ready")


@subscribe("applications.registry.updated")
async def on_application_registry_updated(_event: Any) -> None:
    from adaos.services.source_policy import source_policy, verify_source_release, SourcePolicyError
    payload = getattr(_event, "payload", None)
    notice = None
    if isinstance(payload, Mapping):
        branch = str(payload.get("source_branch") or payload.get("registry_ref") or "main")
        revision = str(payload.get("registry_revision") or "")
        try:
            selected = source_policy()
            if revision:
                verify_source_release(branch, revision, policy=selected)
                notice = {"branch": branch, "revision": revision, "received_at": utc_now()}
            elif not selected.get("confirmed") or selected["branch"] != branch:
                return
        except SourcePolicyError as exc:
            _LOG.info("Application registry notice rejected: %s", exc)
            return
    request_application_registry_sync("applications.registry.updated", registry_notice=notice)


__all__ = [
    "on_application_registry_updated",
    "on_runtime_ready",
    "request_application_registry_sync",
]
