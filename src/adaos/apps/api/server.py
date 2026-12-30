# src/adaos/apps/api/server.py
# NOTE: CLI (`adaos ...`) loads `.env`, but direct `uvicorn adaos.apps.api.server:app` does not.
# Many subsystems (notably NATS-over-WS tuning) rely on env vars, so best-effort load `.env` here too.
import os
from pathlib import Path
import gc
import logging
import time
from starlette.staticfiles import StaticFiles

from adaos.services.browser_assets import publish_system_resource_descriptors, static_assets_directory
from adaos.services.env_policy import truthy
from adaos.services.zone_hosts import DEFAULT_PUBLIC_ROOT_BASE_URL


class BrowserAssetStaticFiles(StaticFiles):
    async def get_response(self, path, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        if str(path or "").replace("\\", "/").startswith("blobs/sha256/"):
            response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        return response


def _parse_dotenv(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return data
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if not k:
            continue
        data[k] = v.strip().strip('"').strip("'")
    return data


def _search_dotenv_in_parents(start: Path, *, name: str = ".env") -> Path | None:
    try:
        start = start.expanduser().resolve()
    except Exception:
        return None
    for base in (start, *start.parents):
        cand = base / name
        try:
            if cand.exists():
                return cand
        except Exception:
            continue
    return None


def _resolve_dotenv_path() -> Path | None:
    raw = str(os.getenv("ADAOS_SHARED_DOTENV_PATH") or "").strip()
    if raw:
        try:
            p = Path(raw).expanduser().resolve()
            if p.exists():
                return p
        except Exception:
            pass

    # Core-slot runtime sets cwd to the slot repo dir; search parents (covers `~/adaos/.adaos/state/core_slots/...` -> `~/adaos/.env`).
    try:
        cwd = Path.cwd()
    except Exception:
        cwd = None
    if cwd is not None:
        found = _search_dotenv_in_parents(cwd)
        if found is not None:
            return found

    # Best-effort: search relative to code location as well.
    try:
        here = Path(__file__).resolve()
        found = _search_dotenv_in_parents(here.parent)
        if found is not None:
            return found
    except Exception:
        pass
    return None


def _maybe_load_dotenv() -> None:
    path = _resolve_dotenv_path()
    if path is None:
        return
    try:  # pragma: no cover
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(str(path), override=False)
        return
    except Exception:
        pass
    # Fallback when python-dotenv is absent: still honor values from `.env` without overwriting existing vars.
    for k, v in _parse_dotenv(path).items():
        os.environ.setdefault(str(k), str(v))


_maybe_load_dotenv()
try:  # pragma: no cover
    # Keep old behavior for compatibility, but `_maybe_load_dotenv()` above already resolved the desired `.env`.
    from dotenv import find_dotenv, load_dotenv  # type: ignore

    load_dotenv((os.getenv("ADAOS_SHARED_DOTENV_PATH") or "").strip() or find_dotenv(), override=False)
except Exception:
    pass


_startup_log = logging.getLogger("adaos.startup")
_runtime_log = logging.getLogger("adaos.runtime")


def _startup_stage_logs_enabled() -> bool:
    value = os.getenv("ADAOS_STARTUP_STAGE_LOGS")
    return True if value is None else truthy(value)


class _StartupTimer:
    def __init__(self, stage: str):
        self.stage = stage
        self.started = 0.0

    def __enter__(self):
        self.started = time.perf_counter()
        if _startup_stage_logs_enabled():
            _startup_log.info("startup stage start stage=%s", self.stage)
        return self

    def __exit__(self, exc_type, exc, tb):
        duration = time.perf_counter() - self.started
        if exc is None:
            if _startup_stage_logs_enabled():
                _startup_log.info("startup stage done stage=%s duration_s=%.3f", self.stage, duration)
        else:
            _startup_log.warning(
                "startup stage failed stage=%s duration_s=%.3f error=%s",
                self.stage,
                duration,
                type(exc).__name__,
            )
        return False

try:  # pragma: no cover
    from adaos.services.runtime_dotenv import apply_runtime_dotenv_overrides

    apply_runtime_dotenv_overrides(dotenv_path=(os.getenv("ADAOS_SHARED_DOTENV_PATH") or "").strip() or None)
except Exception:
    pass

from fastapi import FastAPI, Depends, HTTPException, BackgroundTasks, Request
from fastapi.responses import Response
from fastapi.middleware.cors import CORSMiddleware
from adaos.apps.api.response_work import WorkerGZipMiddleware
from adaos.apps.api.notification_relay_http import NotificationRelayEgress
from contextlib import asynccontextmanager

from adaos.apps.api.runtime_lifecycle import RuntimeApplicationLifecycle

from pydantic import BaseModel, Field
import asyncio
import json
import logging
import platform
import signal
import sys
import threading
import uuid
from typing import Any, Literal, Mapping
from urllib.parse import urlparse

def _maybe_set_windows_selector_loop() -> None:
    if os.name != "nt":
        return
    raw = os.getenv("ADAOS_WIN_SELECTOR_LOOP")
    enabled = False
    if raw is not None:
        enabled = truthy(raw, default=False)
    # Selector loop is retained only as an opt-in diagnostic mode. Normal
    # Windows runtime should stay on the Proactor-capable asyncio default.
    if not enabled:
        return
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        if os.getenv("HUB_NATS_TRACE", "0") == "1" or os.getenv("ADAOS_CLI_DEBUG", "0") == "1":
            print("[AdaOS] Windows selector event loop policy enabled (api.server, ADAOS_WIN_SELECTOR_LOOP=1)", file=sys.stderr)
    except Exception:
        pass


_maybe_set_windows_selector_loop()

from adaos.apps.api.auth import require_token
from adaos.build_info import BUILD_INFO
from adaos.sdk.data import bus as sdk_data_bus
from adaos.sdk.data.env import get_tts_backend
from adaos.adapters.audio.tts.native_tts import NativeTTS
from adaos.integrations.rhasspy.tts import RhasspyTTSAdapter

from adaos.apps.bootstrap import init_ctx
from adaos.services.bootstrap import (
    is_ready,
    request_hub_root_reconnect,
    request_member_hub_reconnect,
    run_boot_sequence,
    shutdown,
)
from adaos.services.observe import start_observer, stop_observer
from adaos.services.agent_context import get_ctx
from adaos.services.router import RouterService
from adaos.services.reliability import ReadinessStatus, set_integration_readiness
from adaos.services.skill.service_supervisor import get_service_supervisor
from adaos.services.registry.subnet_directory import get_directory
from adaos.services.agent_context import get_ctx as _get_ctx
from adaos.services.io_console import print_text
from adaos.services.capacity import install_io_in_capacity, get_local_capacity
from adaos.services.core_update import clear_plan as clear_core_update_plan
from adaos.services.core_update import read_last_result as read_core_update_last_result
from adaos.services.core_update import read_plan as read_core_update_plan
from adaos.services.core_update import read_status as read_core_update_status
from adaos.services.core_update import write_plan as write_core_update_plan
from adaos.services.core_update import write_status_async as write_core_update_status_async
from adaos.services.core_update_policy import core_update_reactions_disabled_reason
from adaos.services.core_slots import active_slot, active_slot_manifest, slot_status as core_slot_status
from adaos.services.node_config import save_config
from adaos.services.runtime_topology import supervisor_base_candidates_from_env
from adaos.services.runtime_identity import (
    runtime_identity_snapshot,
    runtime_shared_state_write_authorized,
    runtime_transition_role,
)
from adaos.services.runtime_lifecycle import (
    is_draining,
    request_drain,
    reset_runtime_lifecycle,
    runtime_lifecycle_snapshot,
    wait_for_runtime_work,
)


def _truthy_value(value: str | None) -> bool:
    return truthy(value, default=False)


def _background_boot_enabled() -> bool:
    raw = os.getenv("ADAOS_RUNTIME_BACKGROUND_BOOT")
    if raw is not None:
        return _truthy_value(raw)
    return _truthy_value(os.getenv("ADAOS_SUPERVISOR_ENABLED")) or _truthy_value(os.getenv("ADAOS_AUTOSTART_MODE"))


async def _observe_telegram_startup_delivery(
    app: FastAPI, *, settings: Any, subnet_id: str, api_base: str, link_url: str,
) -> None:
    """Observe startup delivery after the Telegram binding probe succeeded.

    Repeated local development refreshes may explicitly omit the greeting.
    A successful binding probe is not evidence of successful message delivery.
    """
    from adaos.services.runtime_environment import runtime_environment_payload

    if (
        _truthy_value(os.getenv("ADAOS_LOCAL_CORE_REFRESH_SILENT_BOOT"))
        and runtime_environment_payload(settings)["envType"] == "dev"
    ):
        try:
            set_integration_readiness(
                "telegram",
                status=ReadinessStatus.UNKNOWN,
                summary="telegram binding validated; startup delivery not checked during local refresh",
                details={
                    "hub_id": subnet_id, "url": link_url,
                    "binding_validated": True, "delivery_validated": False,
                    "startup_notice": "suppressed",
                },
            )
        except Exception:
            pass
        return

    import requests as _requests

    startup_notice_key = "subnet.restarted" if getattr(app.state, "restart_marker", None) else "subnet.started"
    try:
        from adaos.sdk.data.i18n import _ as _t

        message = _t(startup_notice_key)
    except Exception:
        message = startup_notice_key
    send_url = f"{api_base.rstrip('/')}/io/tg/send"
    try:
        alias = display_subnet_alias(
            load_subnet_alias(subnet_id=subnet_id) or getattr(settings, "default_hub", None),
            subnet_id,
        )
        prefixed_text = f"[{alias}]: {message}" if alias else message

        def _safe_post() -> tuple[int, str]:
            sess = _requests.Session()
            try:
                try:
                    sess.trust_env = False
                except Exception:
                    pass
                resp = sess.post(send_url, json={"hub_id": subnet_id, "text": prefixed_text}, timeout=(1.5, 1.5))
                try:
                    body = (resp.text or "")[:300]
                except Exception:
                    body = ""
                return int(resp.status_code or 0), body
            finally:
                try:
                    sess.close()
                except Exception:
                    pass

        with _StartupTimer("telegram_startup_send"):
            status, body = await asyncio.to_thread(_safe_post)
        if status not in (200, 201, 202):
            try:
                set_integration_readiness(
                    "telegram",
                    status=ReadinessStatus.DEGRADED,
                    summary="telegram binding exists, but startup send failed",
                    details={"hub_id": subnet_id, "url": send_url, "status": status, "body": body},
                )
            except Exception:
                pass
            logging.getLogger("adaos.router").warning(
                "telegram broadcast (%s) failed",
                startup_notice_key,
                extra={"hub_id": subnet_id, "status": status, "body": body},
            )
        else:
            try:
                set_integration_readiness(
                    "telegram",
                    status=ReadinessStatus.READY,
                    summary="telegram binding and startup send validated",
                    details={"hub_id": subnet_id, "url": send_url, "status": status},
                )
            except Exception:
                pass
    except Exception:
        try:
            set_integration_readiness(
                "telegram",
                status=ReadinessStatus.DEGRADED,
                summary="telegram binding exists, but startup send raised an exception",
                details={"hub_id": subnet_id, "url": send_url},
            )
        except Exception:
            pass
        logging.getLogger("adaos.router").warning(
            "telegram broadcast (%s) exception", startup_notice_key, exc_info=True
        )


def _post_ready_prewarm_delay_sec() -> float:
    """Leave the first browser requests uncontended after API readiness."""
    raw = str(os.getenv("ADAOS_POST_READY_PREWARM_DELAY_SEC") or "1.5").strip()
    try:
        value = float(raw)
    except Exception:
        value = 1.5
    return min(30.0, max(0.0, value))


def _post_ready_prewarm_first_paint_max_wait_sec() -> float:
    """Bound how long a headless runtime defers optional disk-heavy prewarm."""

    raw = str(
        os.getenv("ADAOS_POST_READY_PREWARM_FIRST_PAINT_MAX_WAIT_SEC") or "45"
    ).strip()
    try:
        value = float(raw)
    except Exception:
        value = 45.0
    return min(300.0, max(0.0, value))


def _post_ready_prewarm_post_paint_grace_sec() -> float:
    """Keep disk-heavy warmup behind the browser's initial datasource burst."""

    raw = str(os.getenv("ADAOS_POST_READY_PREWARM_POST_PAINT_GRACE_SEC") or "30").strip()
    try:
        value = float(raw)
    except Exception:
        value = 30.0
    return min(300.0, max(0.0, value))


def _runtime_event_loop_lag_monitor_enabled() -> bool:
    raw = os.getenv("ADAOS_RUNTIME_EVENT_LOOP_LAG_MONITOR")
    if raw is None:
        return True
    return _truthy_value(raw)


def _runtime_event_loop_lag_interval_sec() -> float:
    try:
        return min(30.0, max(0.1, float(str(os.getenv("ADAOS_RUNTIME_EVENT_LOOP_LAG_INTERVAL_SEC") or "1.0").strip())))
    except Exception:
        return 1.0


def _runtime_event_loop_lag_threshold_ms() -> float:
    try:
        return min(60_000.0, max(10.0, float(str(os.getenv("ADAOS_RUNTIME_EVENT_LOOP_LAG_THRESHOLD_MS") or "250").strip())))
    except Exception:
        return 250.0


def _runtime_event_loop_watchdog_enabled() -> bool:
    raw = os.getenv("ADAOS_RUNTIME_EVENT_LOOP_WATCHDOG")
    if raw is None:
        return _runtime_event_loop_lag_monitor_enabled()
    return _truthy_value(raw)


def _runtime_event_loop_watchdog_interval_sec() -> float:
    try:
        return min(
            30.0,
            max(0.05, float(str(os.getenv("ADAOS_RUNTIME_EVENT_LOOP_WATCHDOG_INTERVAL_SEC") or "0.5").strip())),
        )
    except Exception:
        return 0.5


def _runtime_event_loop_watchdog_report_interval_sec() -> float:
    try:
        return min(
            3600.0,
            max(1.0, float(str(os.getenv("ADAOS_RUNTIME_EVENT_LOOP_WATCHDOG_REPORT_INTERVAL_SEC") or "30").strip())),
        )
    except Exception:
        return 30.0


async def _runtime_event_loop_lag_monitor() -> None:
    from adaos.services.runtime_event_loop_watchdog import monitor_runtime_event_loop_lag

    await monitor_runtime_event_loop_lag(
        interval_sec=_runtime_event_loop_lag_interval_sec(),
        threshold_ms=_runtime_event_loop_lag_threshold_ms(),
    )


async def _runtime_process_activity_monitor() -> None:
    from adaos.services.incident_registry import (
        capture_process_activity_sample,
        process_activity_sample_interval_s,
    )

    interval_sec = process_activity_sample_interval_s()
    while True:
        try:
            await asyncio.to_thread(capture_process_activity_sample)
        except asyncio.CancelledError:
            raise
        except Exception:
            _runtime_log.debug("runtime process activity sample failed", exc_info=True)
        await asyncio.sleep(interval_sec)


async def _restore_runtime_incidents() -> None:
    from adaos.services.incident_registry import load_incident_registry

    try:
        result = await asyncio.to_thread(load_incident_registry)
        if not result.get("ok") and result.get("error") != "not_found":
            _runtime_log.warning("runtime incident registry load failed: %s", result.get("error"))
    except Exception:
        _runtime_log.warning("runtime incident registry load failed", exc_info=True)


async def _run_boot_sequence_logged(app: FastAPI) -> None:
    from adaos.services.runtime_boot_progress import publish_runtime_boot_phase

    readiness = {
        "state": "starting",
        "ready": False,
        "started_at": time.time(),
        "completed_at": None,
        "error_type": None,
    }
    app.state.runtime_boot_readiness = readiness
    try:
        # Publish in-memory readiness before the first asynchronous IO yield.
        # The diagnostic marker is not the runtime's readiness authority.
        await asyncio.to_thread(publish_runtime_boot_phase, "boot_sequence")
        with _StartupTimer("run_boot_sequence"):
            await run_boot_sequence(app)
    except asyncio.CancelledError:
        readiness.update(
            {
                "state": "cancelled",
                "ready": False,
                "completed_at": time.time(),
                "error_type": "CancelledError",
            }
        )
        await asyncio.to_thread(publish_runtime_boot_phase, "cancelled")
        raise
    except Exception as exc:
        readiness.update(
            {
                "state": "failed",
                "ready": False,
                "completed_at": time.time(),
                "error_type": type(exc).__name__,
            }
        )
        _startup_log.exception("runtime boot sequence failed")
        await asyncio.to_thread(publish_runtime_boot_phase, "failed")
        raise
    else:
        readiness.update(
            {
                "state": "ready",
                "ready": True,
                "completed_at": time.time(),
                "error_type": None,
            }
        )
        await asyncio.to_thread(publish_runtime_boot_phase, "ready")
        _startup_log.info(
            "runtime boot readiness reached elapsed_s=%.3f role=%s",
            max(0.0, float(readiness["completed_at"]) - float(readiness["started_at"])),
            runtime_transition_role(),
        )


def _runtime_boot_readiness_payload() -> dict[str, Any]:
    source = getattr(app.state, "runtime_boot_readiness", None)
    if not isinstance(source, dict):
        return {
            "state": "initializing",
            "ready": False,
            "started_at": None,
            "completed_at": None,
            "error_type": None,
        }
    return {
        "state": str(source.get("state") or "initializing"),
        "ready": source.get("ready") is True,
        "started_at": source.get("started_at"),
        "completed_at": source.get("completed_at"),
        "error_type": str(source.get("error_type") or "").strip() or None,
    }


def _promoted_service_start_status_payload() -> dict[str, Any]:
    source = getattr(app.state, "promoted_service_start_status", None)
    if not isinstance(source, dict):
        return {
            "state": "idle",
            "reason": None,
            "update_state": None,
            "update_phase": None,
            "updated_at": None,
        }
    return {
        "state": str(source.get("state") or "unknown"),
        "reason": str(source.get("reason") or "").strip() or None,
        "update_state": str(source.get("update_state") or "").strip() or None,
        "update_phase": str(source.get("update_phase") or "").strip() or None,
        "wait_elapsed_s": source.get("wait_elapsed_s"),
        "service_start_elapsed_s": source.get("service_start_elapsed_s"),
        "error_type": str(source.get("error_type") or "").strip() or None,
        "updated_at": source.get("updated_at"),
    }


def _managed_nlu_install_status_payload() -> dict[str, Any]:
    source = getattr(app.state, "managed_nlu_install_status", None)
    if not isinstance(source, dict):
        return {
            "state": "idle",
            "elapsed_s": None,
            "enabled": None,
            "installed": None,
            "error_type": None,
            "updated_at": None,
        }
    return {
        "state": str(source.get("state") or "unknown"),
        "elapsed_s": source.get("elapsed_s"),
        "enabled": source.get("enabled"),
        "installed": source.get("installed"),
        "error_type": str(source.get("error_type") or "").strip() or None,
        "updated_at": source.get("updated_at"),
    }


def _post_boot_skill_migration_stabilize_sec(*, promoted: bool) -> float:
    if truthy(os.getenv("ADAOS_TESTING")):
        return 0.0
    key = (
        "ADAOS_SKILL_MIGRATION_POST_PROMOTION_STABILIZE_SEC"
        if promoted
        else "ADAOS_SKILL_MIGRATION_POST_BOOT_STABILIZE_SEC"
    )
    # A core restart reconnects existing browsers immediately. Twenty seconds
    # put source migration directly on top of Yjs replay and the first widget
    # fan-out. Keep the maintenance worker outside that interactive window.
    default = 45.0 if promoted else 90.0
    try:
        return max(0.0, min(300.0, float(str(os.getenv(key, default)).strip() or default)))
    except Exception:
        return default


async def _start_post_boot_skill_runtime_migration(
    app: FastAPI,
    *,
    reason: str,
    allow_promoted_candidate: bool = False,
) -> dict[str, Any]:
    boot_task = getattr(app.state, "runtime_boot_task", None)
    if isinstance(boot_task, asyncio.Task) and not boot_task.done():
        await asyncio.shield(boot_task)
    readiness = _runtime_boot_readiness_payload()
    if not bool(readiness.get("ready")):
        return {"ok": False, "started": False, "reason": "runtime_boot_not_ready", "readiness": readiness}
    if runtime_transition_role() == "candidate" and not allow_promoted_candidate:
        app.state.skill_runtime_migration_deferred_for_promotion = True
        _startup_log.info("deferring post-boot skill runtime migration until candidate promotion")
        return {"ok": True, "started": False, "reason": "candidate_deferred"}
    if bool(getattr(app.state, "skill_runtime_migration_started", False)):
        return {"ok": True, "started": False, "reason": "already_started"}
    if bool(getattr(app.state, "skill_runtime_migration_starting", False)):
        return {"ok": True, "started": False, "reason": "already_starting"}

    from adaos.services.core_slots import active_slot_manifest
    from adaos.services.skill.runtime_migration_worker import start_background_migration
    from adaos.services.yjs.webspace import default_webspace_id

    manifest = active_slot_manifest()
    migration = (
        manifest.get("skill_runtime_migration")
        if isinstance(manifest, dict) and isinstance(manifest.get("skill_runtime_migration"), dict)
        else {}
    )
    if not (bool(migration.get("background_required")) or bool(migration.get("deferred"))):
        return {"ok": True, "started": False, "reason": "not_required"}
    workspace_lock_path = Path(get_ctx().paths.workspace_dir()) / ".adaos" / "workspace.lock.json"
    sync_workspace = not workspace_lock_path.is_file()
    app.state.skill_runtime_migration_starting = True
    try:
        stabilize_sec = _post_boot_skill_migration_stabilize_sec(promoted=allow_promoted_candidate)
        if stabilize_sec > 0.0:
            _startup_log.info(
                "stabilizing runtime before post-boot skill migration reason=%s delay_s=%.1f",
                reason,
                stabilize_sec,
            )
            await asyncio.sleep(stabilize_sec)
            readiness = _runtime_boot_readiness_payload()
            if not bool(readiness.get("ready")):
                return {
                    "ok": False,
                    "started": False,
                    "reason": "runtime_not_ready_after_stabilization",
                    "stabilize_sec": stabilize_sec,
                    "readiness": readiness,
                }

        # A promoted candidate can remain alive while the supervisor stages the
        # bootstrap root and crosses its own restart boundary.  The regular
        # post-boot path can observe the same short window after that restart.
        # Wait for the core transition instead of dropping migration forever or
        # starting it concurrently with root promotion.
        deadline = time.monotonic() + 60.0
        while True:
            result = await start_background_migration(
                get_ctx(),
                reason=reason,
                webspace_id=default_webspace_id(),
                force=False,
                run_tests=True,
                # Package activation owns materialization only when an active
                # WorkspaceLock exists. Legacy sparse workspaces still need the
                # install path to materialize every runtime-behind skill.
                sync_workspace=sync_workspace,
            )
            if bool(result.get("accepted")):
                app.state.skill_runtime_migration_started = True
                app.state.skill_runtime_migration_deferred_for_promotion = False
                return {
                    "ok": True,
                    "started": True,
                    "reason": reason,
                    "stabilize_sec": stabilize_sec,
                    "worker": result.get("status"),
                }
            rejected_reason = str(result.get("reason") or "")
            retryable_transition = rejected_reason == "core_update_active"
            retryable_lease = allow_promoted_candidate and rejected_reason == "global_migration_running"
            if not (retryable_transition or retryable_lease) or time.monotonic() >= deadline:
                return {
                    "ok": True,
                    "started": False,
                    "reason": rejected_reason or "migration_not_started",
                    "retryable": bool(result.get("retryable")),
                    "stabilize_sec": stabilize_sec,
                    "worker": result.get("status"),
                }
            await asyncio.sleep(5.0)
    except Exception:
        app.state.skill_runtime_migration_started = False
        raise
    finally:
        app.state.skill_runtime_migration_starting = False


async def _run_post_boot_skill_runtime_migration(app: FastAPI, *, reason: str) -> None:
    try:
        await _start_post_boot_skill_runtime_migration(app, reason=reason)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.getLogger("adaos.skill.runtime_migration").warning(
            "failed to schedule post-boot skill runtime migration",
            exc_info=True,
        )


async def _cancel_background_task(task: asyncio.Task[Any] | None, *, timeout: float = 5.0) -> None:
    if task is None or task.done():
        return
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=max(0.1, float(timeout)))
    except asyncio.CancelledError:
        pass
    except Exception:
        _startup_log.warning("background startup task did not stop cleanly", exc_info=True)


async def _to_thread_without_yjs_cyclic_gc(func, /, *args, **kwargs):
    """Run plain-Python work without collecting owner-thread Yjs cycles.

    CPython may start cyclic collection on whichever thread happens to allocate
    the threshold-crossing object.  Once a live ``y_py`` room exists, that can
    finalize an otherwise unreachable YDoc cycle on an arbitrary executor
    worker even when the worker never touched Yjs.  Suspend automatic cyclic
    collection around the bounded offload, then collect and restore it on the
    event-loop owner thread.  Ordinary reference counting remains enabled.
    """

    y_py_loaded = any(
        name == "y_py" or name.startswith("y_py.") for name in sys.modules
    )
    restore_gc = y_py_loaded and gc.isenabled()
    if restore_gc:
        gc.disable()
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    finally:
        if restore_gc:
            try:
                gc.collect()
            finally:
                gc.enable()


def _yjs_owner_gc_interval_sec() -> float:
    raw = str(os.getenv("ADAOS_YJS_OWNER_GC_INTERVAL_SEC") or "30").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = 30.0
    return max(5.0, min(value, 300.0))


def _y_py_loaded() -> bool:
    return any(name == "y_py" or name.startswith("y_py.") for name in sys.modules)


async def _yjs_owner_gc_worker(app: FastAPI) -> None:
    """Collect cyclic Yjs wrappers only from the API event-loop owner thread."""

    from adaos.services.runtime_executor import runtime_control_work_pending
    from adaos.services.yjs.owner_gc import OwnerGcSchedule

    owner_thread_id = threading.get_ident()
    interval_sec = _yjs_owner_gc_interval_sec()
    poll_sec = min(0.1, interval_sec)
    thresholds = gc.get_threshold()
    young_threshold = max(128, min(1024, int(thresholds[0] or 700)))
    middle_threshold = max(10, int(thresholds[1] or 10))
    schedule = OwnerGcSchedule.start(now=time.monotonic(), base_interval=interval_sec)
    app.state.yjs_owner_gc = {
        "active": True,
        "owner_thread_id": owner_thread_id,
        "interval_sec": interval_sec,
        "poll_sec": poll_sec,
        "young_threshold": young_threshold,
        "middle_threshold": middle_threshold,
        "collections": 0,
        "collected": 0,
    }
    while True:
        await asyncio.sleep(poll_sec)
        if threading.get_ident() != owner_thread_id:
            raise RuntimeError("Yjs cyclic collection left its owner thread")
        counts = gc.get_count()
        now = time.monotonic()
        control_busy = runtime_control_work_pending()
        decision = schedule.choose(
            now=now, young_count=counts[0], young_threshold=young_threshold,
            control_busy=control_busy, middle_count=counts[1], middle_threshold=middle_threshold,
        )
        if decision is None:
            continue
        generation, reason = decision
        started = time.perf_counter()
        collected = int(gc.collect(generation) or 0)
        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        schedule.collected(generation, now=time.monotonic())
        state = app.state.yjs_owner_gc
        state["collections"] = int(state.get("collections") or 0) + 1
        state["collected"] = int(state.get("collected") or 0) + collected
        state[f"generation_{generation}_collections"] = (
            int(state.get(f"generation_{generation}_collections") or 0) + 1
        )
        state["last_generation"] = generation
        state["last_reason"] = reason
        state["last_counts_before"] = tuple(counts)
        state["last_control_busy"] = control_busy
        state["last_collected"] = collected
        state["last_duration_ms"] = duration_ms
        state["max_duration_ms"] = max(float(state.get("max_duration_ms") or 0.0), duration_ms)
        state["last_completed_at"] = time.time()
        if duration_ms >= 250.0:
            logging.getLogger("adaos.yjs.owner_gc").warning(
                "Yjs owner-thread cyclic collection slow generation=%d duration_ms=%.1f collected=%d reason=%s young_count=%d control_busy=%s",
                generation,
                duration_ms,
                collected,
                reason,
                counts[0],
                control_busy,
            )


@asynccontextmanager
async def _yjs_owner_gc_runtime(app: FastAPI):
    """Prevent CPython workers from finalizing thread-affine Yjs cycles."""

    if not _y_py_loaded():
        yield
        return
    restore_automatic_gc = gc.isenabled()
    if restore_automatic_gc:
        gc.disable()
    task = asyncio.create_task(_yjs_owner_gc_worker(app), name="yjs-owner-gc")
    try:
        yield
    finally:
        await _cancel_background_task(task)
        try:
            gc.collect()
        finally:
            app.state.yjs_owner_gc = {
                **dict(getattr(app.state, "yjs_owner_gc", {}) or {}),
                "active": False,
            }
            if restore_automatic_gc:
                gc.enable()


async def _wait_for_first_paint_before_post_ready_prewarm(
    *,
    minimum_delay_sec: float,
) -> str:
    """Keep optional catalog/materialization scans out of first paint."""

    started = time.monotonic()
    if minimum_delay_sec > 0.0:
        await asyncio.sleep(minimum_delay_sec)
    maximum_wait_sec = _post_ready_prewarm_first_paint_max_wait_sec()
    while time.monotonic() - started < maximum_wait_sec:
        try:
            from adaos.services.yjs.gateway_ws import desktop_first_paint_observed

            if desktop_first_paint_observed():
                grace_sec = _post_ready_prewarm_post_paint_grace_sec()
                if grace_sec > 0.0:
                    await asyncio.sleep(grace_sec)
                return "first_paint_observed"
        except Exception:
            logging.getLogger("adaos.startup").debug(
                "failed to inspect first-paint readiness before post-ready prewarm",
                exc_info=True,
            )
        await asyncio.sleep(0.25)
    return "headless_grace_expired"


async def _interactive_prewarm_barrier(app: FastAPI, *, minimum_delay_sec: float) -> str:
    barrier = await _wait_for_first_paint_before_post_ready_prewarm(minimum_delay_sec=minimum_delay_sec)
    if barrier != "headless_grace_expired":
        return barrier
    from adaos.services.yjs.gateway_ws import active_yws_connection_total

    if active_yws_connection_total():
        return "interactive_first_paint_pending"
    if getattr(app.state, "application_registry_projection_epoch_id", None):
        from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

        def navigation_readiness() -> str:
            return _application_registry_projection_service().navigation.interactive_navigation_readiness(
                require_prepared=True,
            )

        try:
            if await asyncio.to_thread(navigation_readiness) != "ready":
                return "application_registry_preparing"
        except NavigationProjectionUnavailable:
            return "application_registry_preparing"
    # A transport may have attached while the read was on the executor.
    return "interactive_first_paint_pending" if active_yws_connection_total() else barrier


async def _prewarm_interactive_home_read_models() -> dict[str, Any]:
    """Warm the compact Home read path after first paint, off the event loop."""

    def _warm() -> dict[str, Any]:
        phases_ms: dict[str, float] = {}

        phase_started = time.perf_counter()
        from adaos.services.system_model.catalog import local_capacity_object
        from adaos.services.system_model.service import current_node_object

        subject = current_node_object()
        subject_id = str(getattr(subject, "id", "") or "").strip()
        node_ref = subject_id.split(":", 1)[1] if ":" in subject_id else subject_id
        local_capacity_object(node_id=node_ref or None)
        phases_ms["system_summary"] = round(
            (time.perf_counter() - phase_started) * 1000.0,
            3,
        )

        phase_started = time.perf_counter()
        from adaos.sdk.system import (
            _development_delivery_projection,
            _installed_application_summaries,
            _reliability_projection,
        )
        from adaos.services.yjs.webspace import default_webspace_id

        _installed_application_summaries(
            webspace_id=default_webspace_id(),
            limit=40,
        )
        phases_ms["installed_applications"] = round(
            (time.perf_counter() - phase_started) * 1000.0,
            3,
        )

        phase_started = time.perf_counter()
        _development_delivery_projection()
        phases_ms["development_delivery"] = round(
            (time.perf_counter() - phase_started) * 1000.0,
            3,
        )

        phase_started = time.perf_counter()
        _reliability_projection(webspace_id=default_webspace_id())
        phases_ms["reliability"] = round(
            (time.perf_counter() - phase_started) * 1000.0,
            3,
        )

        # The first browser registration emits an exact device-registry
        # invalidation. Warm the shared identity view so registration can
        # update one browser endpoint while Home loads its scoped catalog.
        phase_started = time.perf_counter()
        from adaos.services.named_entities import get_named_entity_registry

        named_entity_snapshot = get_named_entity_registry(shared_workspace=True).refresh(
            webspace_id=default_webspace_id(),
        )
        phases_ms["named_entity_registry"] = round(
            (time.perf_counter() - phase_started) * 1000.0,
            3,
        )

        phase_started = time.perf_counter()
        from adaos.services.application_registry_projection import ApplicationRegistryProjection
        from adaos.services.runtime_paths import current_state_dir

        registry = ApplicationRegistryProjection(current_state_dir())
        projects = registry.list_development_projects(limit=500)
        phases_ms["development_projects"] = round(
            (time.perf_counter() - phase_started) * 1000.0,
            3,
        )
        phase_started = time.perf_counter()
        from adaos.services.builder.project_catalog import BuilderProjectCatalogService
        catalog_metadata = BuilderProjectCatalogService.from_context().refresh_file_metadata()
        phases_ms["builder_catalog_file_metadata"] = round((time.perf_counter()-phase_started)*1000, 3)
        return {
            "ok": True,
            "project_total": len(projects),
            "builder_catalog_file_metadata": catalog_metadata,
            "named_entity_total": len(
                list((named_entity_snapshot.payload or {}).get("items") or ())
            ),
            "phases_ms": phases_ms,
        }

    return await _to_thread_without_yjs_cyclic_gc(_warm)


async def _run_post_ready_interactive_home_read_model_prewarm(app: FastAPI) -> None:
    """Warm optional Home caches only after recovery/control HTTP is available."""

    app.state.interactive_home_read_model_prewarm = {
        "ok": None,
        "state": "waiting",
    }
    # Yield past the lifespan boundary and hold the optional scan behind the
    # first-paint barrier. A fixed delay races browsers that connect just after
    # Uvicorn opens its socket.
    barrier = await _interactive_prewarm_barrier(app, minimum_delay_sec=1.0)
    if barrier != "headless_grace_expired":
        try:
            from adaos.services.yjs.gateway_ws import active_yws_connection_total

            active_connections = active_yws_connection_total()
        except Exception:
            active_connections = 0
        app.state.interactive_home_read_model_prewarm = {
            "ok": None,
            "state": "deferred",
            "reason": "interactive_session_active" if barrier == "first_paint_observed" else barrier,
            "active_yws_connections": active_connections,
            "barrier": barrier,
        }
        logging.getLogger("adaos.startup").info(
            "interactive Home read model prewarm deferred barrier=%s active_yws_connections=%s",
            barrier, active_connections,
        )
        return
    try:
        with _StartupTimer("post_ready_prewarm_interactive_home_read_models"):
            result = await _prewarm_interactive_home_read_models()
        app.state.interactive_home_read_model_prewarm = {
            **dict(result or {}),
            "state": "completed",
        }
        logging.getLogger("adaos.startup").info(
            "post-ready interactive Home read models prewarmed phases_ms=%s",
            app.state.interactive_home_read_model_prewarm.get("phases_ms"),
        )
    except asyncio.CancelledError:
        app.state.interactive_home_read_model_prewarm = {
            "ok": None,
            "state": "cancelled",
        }
        raise
    except Exception:
        app.state.interactive_home_read_model_prewarm = {
            "ok": False,
            "state": "failed",
            "error_type": "prewarm_failed",
        }
        logging.getLogger("adaos.startup").warning(
            "failed to prewarm interactive Home read models after HTTP readiness",
            exc_info=True,
        )


async def _prewarm_selected_trial_runtimes() -> dict[str, Any]:
    """Verify selected immutable Trial executors before accepting HTTP work.

    Integrity verification is mandatory, but performing the first recursive
    verification inside a mounted page's first datasource makes every sibling
    widget wait on the same runtime lock.  RuntimeSelections are already the
    bounded set of executable authorities, so warming only their declared
    skill components moves that cost to admission without scanning Builder or
    unpublished Applications.
    """

    def _warm() -> dict[str, Any]:
        from adaos.services.applications.runtime_selection import selected_trial_exact
        from adaos.services.applications.store import ApplicationStore
        from adaos.services.skill.tool_contract import declared_skill_webui_owner

        ctx = _get_ctx()
        store = ApplicationStore(Path(ctx.paths.state_dir()))
        selected = [
            item
            for item in store.list_runtime_selections()
            if str(item.runtime_root_ref or "").startswith("trial:")
        ]
        warmed: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        seen: set[tuple[str, str, str]] = set()
        for selection in selected[:16]:
            try:
                release = store.get_release(
                    selection.application_id,
                    selection.release_digest,
                )
            except Exception as exc:
                errors.append(
                    {
                        "application_id": selection.application_id,
                        "error_type": type(exc).__name__,
                    }
                )
                continue
            components = [
                item
                for item in release.project_release.components
                if item.kind == "skill"
            ]
            for component in components[:32]:
                key = (
                    selection.application_id,
                    selection.release_digest,
                    component.artifact_id,
                )
                if key in seen:
                    continue
                seen.add(key)
                started = time.perf_counter()
                try:
                    runtime = selected_trial_exact(
                        ctx,
                        selection.webspace_id,
                        selection.application_id,
                        selection.release_digest,
                        "skill",
                        component.artifact_id,
                        True,
                    )
                    if runtime is None:
                        continue
                    manager = runtime.ready_manager(component.artifact_id)
                    # Prime the immutable manifest document used by both tool
                    # authorization and shared-component ownership checks.
                    declared_skill_webui_owner(
                        manager,
                        skill_name=component.artifact_id,
                        dev=False,
                    )
                    # Import and execute the two bounded Management System
                    # read models while the process is still outside HTTP
                    # admission.  A summary-only warmup primed imports but left
                    # the first visible dashboard doing cold application,
                    # development-report and reliability reads while YWS tabs
                    # were reconnecting.
                    runtime_tool_warm_error = None
                    if component.artifact_id == "web_desktop_runtime_skill":
                        try:
                            for section in ("dashboard", "node_dashboard"):
                                manager.run_tool(
                                    component.artifact_id,
                                    "get_system_overview",
                                    {
                                        "section": section,
                                        "webspace_id": selection.webspace_id,
                                    },
                                    bypass_yjs_guard=True,
                                )
                        except Exception as exc:
                            # Import warmup is an optimization.  A tool may
                            # legitimately require request-bound Application
                            # context, so it must not discard the successfully
                            # verified runtime/release authority.
                            runtime_tool_warm_error = (
                                f"{type(exc).__name__}: {exc}"
                            )[:500]
                    warmed.append(
                        {
                            "application_id": selection.application_id,
                            "webspace_id": selection.webspace_id,
                            "release_digest": selection.release_digest,
                            "skill": component.artifact_id,
                            "runtime_tool_warm_error": runtime_tool_warm_error,
                            "duration_ms": round(
                                (time.perf_counter() - started) * 1000.0,
                                3,
                            ),
                        }
                    )
                except Exception as exc:
                    errors.append(
                        {
                            "application_id": selection.application_id,
                            "skill": component.artifact_id,
                            "error_type": type(exc).__name__,
                        }
                    )
        return {
            "ok": not errors,
            "selection_total": len(selected),
            "warmed_total": len(warmed),
            "warmed": warmed,
            "errors": errors,
        }

    started = time.perf_counter()
    result = await _to_thread_without_yjs_cyclic_gc(_warm)
    result["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
    return result


async def _prewarm_selected_yjs_rooms(
    trial_prewarm: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Replay only the bootstrap desktop before HTTP admission.

    A persisted materialization gives the browser an immediate render model,
    but the first live YWS connection still has to create the authoritative
    room and replay its store.  Doing that concurrently with first-page tool
    calls caused GIL/import/SQLite contention. A retained runtime selection
    does not mean its browser is open: old test and DEV selections can require
    expensive source reconstruction after a Core/schema update. Keep their
    normal get_room admission lazy rather than blocking the whole API on them.
    Trial integrity and Application authority checks remain independent.
    """

    from adaos.services.yjs.gateway_ws import y_server
    from adaos.services.yjs.webspace import default_webspace_id

    desktop = str(default_webspace_id() or '').strip()
    webspaces = [desktop] if desktop else []
    warmed: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for webspace_id in webspaces:
        started = time.perf_counter()
        try:
            room = await y_server.get_room(webspace_id)
            warmed.append(
                {
                    "webspace_id": webspace_id,
                    "ready": bool(getattr(room, "ready", False)),
                    "duration_ms": round(
                        (time.perf_counter() - started) * 1000.0,
                        3,
                    ),
                }
            )
        except Exception as exc:
            errors.append(
                {
                    "webspace_id": webspace_id,
                    "error_type": type(exc).__name__,
                }
            )
    return {
        "ok": not errors,
        "selected_total": len(webspaces),
        "warmed_total": len(warmed),
        "warmed": warmed,
        "errors": errors,
    }


async def _prewarm_selected_application_authorities(
    trial_prewarm: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Prime caller-independent authority for the bounded selected releases."""

    from adaos.apps.api.tool_bridge import (
        prewarm_selected_application_tool_authority,
    )

    ctx = _get_ctx()
    rows = list((trial_prewarm or {}).get("warmed") or ())
    warmed: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in rows[:32]:
        if not isinstance(item, Mapping):
            continue
        application_id = str(item.get("application_id") or "").strip()
        webspace_id = str(item.get("webspace_id") or "").strip()
        release_digest = str(item.get("release_digest") or "").strip()
        skill = str(item.get("skill") or "").strip()
        key = (webspace_id, application_id, release_digest, skill)
        if not all(key) or key in seen:
            continue
        seen.add(key)
        scenario_id = "web_desktop" if skill == "web_desktop_runtime_skill" else ""
        tools = (
            (
                "get_system_overview",
                "list_developments",
                "list_devices",
                "get_system_dashboard",
                "get_node_dashboard",
                "get_subscription_usage",
            )
            if skill == "web_desktop_runtime_skill"
            else ()
        )
        try:
            warmed.append(
                await prewarm_selected_application_tool_authority(
                    ctx,
                    webspace_id=webspace_id,
                    application_id=application_id,
                    release_digest=release_digest,
                    scenario_id=scenario_id,
                    skill_name=skill,
                    public_tools=tools,
                )
            )
        except Exception as exc:
            errors.append(
                {
                    "application_id": application_id,
                    "skill": skill,
                    "error_type": type(exc).__name__,
                }
            )
    return {
        "ok": not errors,
        "warmed_total": len(warmed),
        "warmed": warmed,
        "errors": errors,
    }


async def _run_post_ready_selected_runtime_prewarm(app: FastAPI) -> None:
    """Prime selected Trial runtimes without delaying API readiness.

    Exact Trial verification remains mandatory at execution time. This warmup
    only removes first-call cost, so it must not hold the lifespan boundary or
    compete with an interactive browser's first datasource burst.
    """

    app.state.selected_trial_runtime_prewarm = {
        "ok": None, "state": "waiting", "warmed": [],
    }
    app.state.selected_application_authority_prewarm = {
        "ok": None, "state": "waiting", "warmed": [],
    }
    app.state.selected_yjs_room_prewarm = {
        "ok": None, "state": "waiting", "warmed": [],
    }
    barrier = await _interactive_prewarm_barrier(app, minimum_delay_sec=0.5)
    if barrier != "headless_grace_expired":
        deferred = {
            "ok": None,
            "state": "deferred",
            "reason": "interactive_first_paint_observed" if barrier == "first_paint_observed" else barrier,
            "barrier": barrier,
            "warmed": [],
        }
        app.state.selected_trial_runtime_prewarm = dict(deferred)
        app.state.selected_application_authority_prewarm = dict(deferred)
        app.state.selected_yjs_room_prewarm = dict(deferred)
        logging.getLogger("adaos.startup").info(
            "selected Trial and Application authority prewarm deferred barrier=%s", barrier,
        )
        return
    try:
        with _StartupTimer("post_ready_prewarm_selected_trial_runtimes"):
            trial_result = await _prewarm_selected_trial_runtimes()
        app.state.selected_trial_runtime_prewarm = {
            **dict(trial_result or {}), "state": "completed", "barrier": barrier,
        }
        with _StartupTimer("post_ready_prewarm_selected_application_authorities"):
            authority_result = await _prewarm_selected_application_authorities(
                app.state.selected_trial_runtime_prewarm
            )
        app.state.selected_application_authority_prewarm = {
            **dict(authority_result or {}), "state": "completed", "barrier": barrier,
        }
        with _StartupTimer("post_ready_prewarm_selected_yjs_rooms"):
            room_result = await _prewarm_selected_yjs_rooms(
                app.state.selected_trial_runtime_prewarm
            )
        app.state.selected_yjs_room_prewarm = {
            **dict(room_result or {}), "state": "completed", "barrier": barrier,
        }
    except asyncio.CancelledError:
        cancelled = {"ok": None, "state": "cancelled", "warmed": []}
        app.state.selected_trial_runtime_prewarm = dict(cancelled)
        app.state.selected_application_authority_prewarm = dict(cancelled)
        app.state.selected_yjs_room_prewarm = dict(cancelled)
        raise
    except Exception:
        failed = {
            "ok": False,
            "state": "failed",
            "errors": [{"error_type": "prewarm_failed"}],
            "warmed": [],
        }
        app.state.selected_trial_runtime_prewarm = dict(failed)
        app.state.selected_application_authority_prewarm = dict(failed)
        app.state.selected_yjs_room_prewarm = dict(failed)
        logging.getLogger("adaos.startup").warning(
            "failed to prewarm selected runtimes after HTTP readiness",
            exc_info=True,
        )


async def _run_post_ready_catalog_and_materialization_prewarm(app: FastAPI) -> None:
    """Warm optional catalogs after the API can serve persisted state."""
    started = time.perf_counter()
    delay_sec = _post_ready_prewarm_delay_sec()
    status: dict[str, Any] = {
        "state": "waiting",
        "started_at": time.time(),
        "completed_at": None,
        "delay_sec": delay_sec,
        "phases_ms": {},
        "errors": [],
    }
    app.state.post_ready_catalog_materialization_prewarm = status
    try:
        barrier = await _wait_for_first_paint_before_post_ready_prewarm(
            minimum_delay_sec=delay_sec,
        )
        status["barrier"] = barrier
        status["barrier_wait_ms"] = round(
            (time.perf_counter() - started) * 1000.0,
            3,
        )
        logging.getLogger("adaos.startup").info(
            "post-ready catalog/materialization prewarm admitted barrier=%s waited_ms=%s",
            barrier,
            status["barrier_wait_ms"],
        )
    except asyncio.CancelledError:
        status["state"] = "cancelled"
        status["completed_at"] = time.time()
        status["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
        raise

    if barrier == "headless_grace_expired":
        # No user has asked for a desktop yet.  A broad scan of Builder and
        # every Webspace has no first-paint value in this state and, worse,
        # cannot be cancelled once its filesystem work is running.  A browser
        # arriving just after the old 45-second deadline therefore contended
        # with a 20+ second background scan.  Keep the data lazy and let an
        # actual request warm only the projection it needs.
        status.update(
            {
                "state": "deferred",
                "skip_reason": "no_interactive_first_paint",
                "completed_at": time.time(),
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0,
                    3,
                ),
            }
        )
        logging.getLogger("adaos.startup").info(
            "post-ready broad prewarm deferred because no interactive first paint was observed"
        )
        return

    # Keep every optional warmup away from the interactive path.  Starting a
    # compact read-model warmup *after* observing a paint still races the
    # datasource burst of that page (and, with a previously connected browser,
    # can race a completely different page tens of seconds later).  The
    # bounded Home models are now prepared before HTTP admission; post-ready
    # work is therefore strictly deferred while a browser is active.
    if barrier == "first_paint_observed":
        try:
            from adaos.services.yjs.gateway_ws import active_yws_connection_total

            active_connections = active_yws_connection_total()
        except Exception:
            active_connections = 0
        status["state"] = "deferred"
        status.update(
            {
                "skip_reason": "interactive_first_paint_observed",
                "active_yws_connections": active_connections,
                "completed_at": time.time(),
                "duration_ms": round(
                    (time.perf_counter() - started) * 1000.0,
                    3,
                ),
            }
        )
        logging.getLogger("adaos.startup").info(
            "post-ready optional prewarm deferred during interactive session "
            "state=%s connections=%s",
            status["state"],
            active_connections,
        )
        return
    status["state"] = "running"

    phase_started = time.perf_counter()
    try:
        from adaos.services.builder import BuilderProjectCatalogService

        with _StartupTimer("post_ready_prewarm_builder_project_catalog"):
            await _to_thread_without_yjs_cyclic_gc(
                BuilderProjectCatalogService.from_context().list_projects,
                limit=5000,
            )
    except asyncio.CancelledError:
        status["state"] = "cancelled"
        raise
    except Exception as exc:
        status["errors"].append(
            {"phase": "builder_project_catalog", "error_type": type(exc).__name__}
        )
        logging.getLogger("adaos.api.server").debug(
            "failed to prewarm Builder project catalog", exc_info=True
        )
    finally:
        status["phases_ms"]["builder_project_catalog"] = round(
            (time.perf_counter() - phase_started) * 1000.0, 3
        )

    try:
        from adaos.services.scenario.webspace_runtime import (
            hydrate_webspace_materialization_statuses,
            prewarm_webspace_materialization_sources,
        )

        phase_started = time.perf_counter()
        with _StartupTimer("post_ready_prewarm_webspace_materialization_sources"):
            materialization_prewarm = await prewarm_webspace_materialization_sources()
            app.state.webspace_materialization_source_prewarm = materialization_prewarm
        status["phases_ms"]["materialization_sources"] = round(
            (time.perf_counter() - phase_started) * 1000.0, 3
        )

        phase_started = time.perf_counter()
        with _StartupTimer("post_ready_hydrate_webspace_materialization_statuses"):
            hydration = await hydrate_webspace_materialization_statuses(materialization_prewarm)
            app.state.webspace_materialization_hydration = hydration
        status["phases_ms"]["materialization_hydration"] = round(
            (time.perf_counter() - phase_started) * 1000.0, 3
        )
        hydration_items = [
            item for item in hydration.get("webspaces") or [] if isinstance(item, dict)
        ]
        hydration_profile_items = [
            item
            for item in hydration_items
            if not bool(item.get("deferred")) or not bool(item.get("ok", True))
        ]
        hydration_profile_ids = {
            str(item.get("webspace_id") or "") for item in hydration_profile_items
        }
        hydration_profile_items.extend(
            sorted(
                (
                    item
                    for item in hydration_items
                    if str(item.get("webspace_id") or "") not in hydration_profile_ids
                ),
                key=lambda item: float(item.get("duration_ms") or 0.0),
                reverse=True,
            )[:5]
        )
        logging.getLogger("adaos.startup").info(
            "post-ready webspace materialization hydration profile duration_ms=%s "
            "phases_ms=%s webspace_total=%s sampled_webspaces=%s",
            hydration.get("duration_ms"),
            hydration.get("phases_ms"),
            len(hydration_items),
            [
                {
                    "webspace_id": item.get("webspace_id"),
                    "duration_ms": item.get("duration_ms"),
                    "timings_ms": item.get("timings_ms"),
                    "rebuild_timings_ms": item.get("rebuild_timings_ms"),
                    "semantic_rebuild_timings_ms": item.get(
                        "semantic_rebuild_timings_ms"
                    ),
                    "ydoc_timings_ms": item.get("ydoc_timings_ms"),
                    "phase_timings_ms": item.get("phase_timings_ms"),
                }
                for item in hydration_profile_items
            ],
        )
    except asyncio.CancelledError:
        status["state"] = "cancelled"
        raise
    except Exception as exc:
        status["errors"].append(
            {"phase": "webspace_materialization", "error_type": type(exc).__name__}
        )
        logging.getLogger("adaos.api.server").warning(
            "failed to initialize webspace materialization runtime", exc_info=True
        )
    finally:
        if status["state"] != "cancelled":
            status["state"] = "complete" if not status["errors"] else "degraded"
        status["completed_at"] = time.time()
        status["duration_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
        logging.getLogger("adaos.startup").info(
            "post-ready catalog/materialization prewarm finished state=%s duration_ms=%s phases_ms=%s",
            status["state"],
            status["duration_ms"],
            status["phases_ms"],
        )


def _artifact_observation_poll_seconds() -> float:
    try:
        value = float(os.getenv("ADAOS_ARTIFACT_OBSERVATION_POLL_SEC", "15"))
    except (TypeError, ValueError):
        value = 15.0
    return min(300.0, max(1.0, value))


def _publish_artifact_activation_observation(ctx: Any, payload: dict[str, Any]) -> None:
    ctx.bus.publish(
        DomainEvent(
            type="artifact.activation.observed",
            payload=payload,
            source="artifact.activation",
            ts=time.time(),
        )
    )


async def _artifact_delayed_verification_worker(ctx: Any) -> None:
    from adaos.services.artifact_pipeline import (
        ContentAddressedPackageStore,
        WorkspaceActivationManager,
    )

    state_root = Path(ctx.paths.state_dir()) / "artifact_pipeline"
    manager = WorkspaceActivationManager(
        workspace_root=Path(ctx.paths.workspace_dir()),
        package_store=ContentAddressedPackageStore(state_root / "packages"),
        state_root=state_root / "activation",
    )
    interval = _artifact_observation_poll_seconds()
    while True:
        try:
            results = await asyncio.to_thread(
                manager.run_due_delayed_verifications,
                limit=32,
            )
            for result in results:
                status = str(result.get("status") or "unknown")
                ticket_id = None
                if status == "failed":
                    try:
                        from adaos.services.development_tickets import (
                            DevelopmentTicketService,
                        )

                        report = await asyncio.to_thread(
                            DevelopmentTicketService().report_artifact_activation_observation,
                            result,
                        )
                        ticket_id = (report.get("ticket") or {}).get("ticket_id")
                    except Exception:
                        _startup_log.debug(
                            "failed to record delayed artifact verification Dev Ticket",
                            exc_info=True,
                        )
                payload = {
                    "observation_id": result.get("observation_id"),
                    "status": status,
                    "expected_lock_digest": result.get("expected_lock_digest"),
                    "observed_lock_digest": result.get("observed_lock_digest"),
                    "error": result.get("error"),
                    "dev_ticket_id": ticket_id,
                }
                try:
                    _publish_artifact_activation_observation(ctx, payload)
                except Exception:
                    _startup_log.debug(
                        "failed to emit delayed artifact verification event",
                        exc_info=True,
                    )
                if status == "failed":
                    _startup_log.warning(
                        "delayed artifact verification failed observation_id=%s lock=%s error=%s",
                        result.get("observation_id"),
                        result.get("expected_lock_digest"),
                        result.get("error"),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            _startup_log.warning(
                "delayed artifact verification scan failed",
                exc_info=True,
            )
        await asyncio.sleep(interval)
from adaos.services.runtime_memory_profile import finish_active_runtime_memory_profile
from adaos.services.personalization_runtime import current_user_id
from adaos.services.root_mcp.logs import aggregate_subnet_logs, list_local_logs, normalize_log_category
from adaos.services.root_mcp.model import RootMcpResponseEnvelope
from adaos.services.root_mcp.service import invoke_tool as invoke_root_mcp_tool
from adaos.services.supervisor_memory import supervisor_memory_session_artifacts_dir
from adaos.services.subnet_alias import display_subnet_alias, load_subnet_alias, save_subnet_alias
from adaos.domain import Event as DomainEvent

init_ctx()

_DEFAULT_SHUTDOWN_DRAIN_SEC = 5.0
_DEFAULT_SHUTDOWN_SIGNAL_DELAY_SEC = 0.2
_DEFAULT_UPDATE_COUNTDOWN_SEC = 60.0


def _write_runtime_profile_shutdown_debug(payload: dict[str, Any]) -> None:
    session_id = str(os.getenv("ADAOS_SUPERVISOR_PROFILE_SESSION_ID") or "").strip()
    if not session_id:
        return
    try:
        path = (supervisor_memory_session_artifacts_dir(session_id) / "runtime-admin-shutdown-debug.json").resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        _runtime_log.warning("failed to persist runtime admin shutdown debug payload", exc_info=True)


def _runtime_identity_public_payload() -> dict[str, Any]:
    from adaos.build_info import runtime_source_identity

    identity = runtime_identity_snapshot()
    slot_name = ""
    # A checkout already has an admitted boot source and no slot. Do not
    # synchronously observe the unrelated next-boot slot marker on ping.
    if os.getenv("ADAOS_SUPERVISOR_SOURCE_MODE") != "checkout":
        try:
            slot_name = str(active_slot() or "").strip().upper()
        except Exception:
            slot_name = ""
    runtime_port = None
    try:
        runtime_port_value = int(str(os.getenv("ADAOS_RUNTIME_PORT") or "").strip() or "0")
        if runtime_port_value > 0:
            runtime_port = runtime_port_value
    except Exception:
        runtime_port = None
    transition_role = str(identity.get("transition_role") or runtime_transition_role() or "active").strip().lower() or "active"
    shared_state_write_authorized = bool(
        identity.get("shared_state_write_authorized", runtime_shared_state_write_authorized())
    )
    source = runtime_source_identity()
    return {
        "runtime_instance_id": str(identity.get("runtime_instance_id") or "").strip() or None,
        "source": {
            key: source.get(key)
            for key in ("branch", "commit", "version", "source_dirty", "package_digest", "slot", "mode")
        },
        "transition_role": transition_role,
        "shared_state_write_authorized": shared_state_write_authorized,
        "slot": slot_name or None,
        "runtime_port": runtime_port,
        "admin_mutation_allowed": shared_state_write_authorized,
    }


def _compact_public_update_status(status: dict[str, Any] | None) -> dict[str, Any]:
    source = status if isinstance(status, dict) else {}
    return {
        "action": str(source.get("action") or "").strip().lower() or None,
        "state": str(source.get("state") or "").strip().lower() or "unknown",
        "phase": str(source.get("phase") or "").strip().lower() or "",
        "message": str(source.get("message") or "").strip(),
        "target_rev": str(source.get("target_rev") or "").strip(),
        "target_version": str(source.get("target_version") or "").strip(),
        "planned_reason": str(source.get("planned_reason") or "").strip() or None,
        "min_update_period_sec": source.get("min_update_period_sec"),
        "scheduled_for": source.get("scheduled_for"),
        "subsequent_transition": bool(source.get("subsequent_transition")),
        "subsequent_transition_requested_at": source.get("subsequent_transition_requested_at"),
        "candidate_prewarm_state": str(source.get("candidate_prewarm_state") or "").strip() or None,
        "candidate_prewarm_message": str(source.get("candidate_prewarm_message") or "").strip() or None,
        "candidate_prewarm_ready_at": source.get("candidate_prewarm_ready_at"),
        "restart_mode": str(source.get("restart_mode") or "").strip() or None,
        "restart_requested_at": source.get("restart_requested_at"),
        "updated_at": source.get("updated_at"),
    }


def _ensure_runtime_admin_mutation_allowed(action: str) -> None:
    info = _runtime_identity_public_payload()
    if info.get("admin_mutation_allowed") is True:
        return
    raise HTTPException(
        status_code=409,
        detail={
            "ok": False,
            "error": "candidate_runtime_is_passive",
            "message": (
                f"candidate runtime rejects {str(action or 'mutation').strip() or 'mutation'} "
                "until supervisor cutover completes"
            ),
            "runtime": info,
        },
    )


def _ensure_runtime_update_restart_authority(action: str) -> None:
    raise HTTPException(
        status_code=503,
        detail={
            "ok": False,
            "error": "update_restart_authority_unavailable",
            "action": str(action or "update.start").strip() or "update.start",
            "message": (
                "runtime refused local update fallback because no supervisor restart authority is configured; "
                "start AdaOS in supervisor-managed mode before retrying"
            ),
            "runtime": _runtime_identity_public_payload(),
            "supervisor_bases": _runtime_admin_supervisor_bases(),
        },
    )


def _promote_project_deployment_authority() -> None:
    from adaos.services.project_deployment import (
        get_project_deployment_runtime,
        register_project_deployment_authority,
    )

    register_project_deployment_authority(get_project_deployment_runtime())


async def _wait_bus_idle(timeout: float) -> bool:
    try:
        waiter = getattr(_get_ctx().bus, "wait_for_idle", None)
        if callable(waiter):
            return bool(await waiter(timeout=max(0.0, float(timeout))))
    except Exception:
        logging.getLogger("adaos.eventbus").debug("wait_for_idle failed", exc_info=True)
    return True


async def _emit_shutdown_event(event_type: str, payload: dict[str, Any], *, drain_timeout: float) -> bool:
    try:
        _get_ctx().bus.publish(
            DomainEvent(
                type=event_type,
                payload=payload,
                source="api",
                ts=time.time(),
            )
        )
    except Exception:
        logging.getLogger("adaos.router").warning("failed to publish shutdown event %s", event_type, exc_info=True)
        return False
    deadline = time.monotonic() + drain_timeout
    idle = await asyncio.to_thread(wait_for_runtime_work, drain_timeout)
    # A worker may publish its final result before releasing its reservation.
    bus_idle = await _wait_bus_idle(max(0.0, deadline - time.monotonic()))
    return idle and bus_idle


async def _request_process_shutdown(delay_sec: float = _DEFAULT_SHUTDOWN_SIGNAL_DELAY_SEC) -> None:
    await asyncio.sleep(max(0.0, float(delay_sec)))
    signal.raise_signal(signal.SIGINT)


def _shutdown_emits_subnet_lifecycle(app: FastAPI) -> bool:
    return str(getattr(app.state, "shutdown_lifecycle_scope", "subnet") or "subnet") != "runtime_retire"


async def _run_core_update_shutdown(app: FastAPI, *, reason: str, drain_timeout_sec: float, signal_delay_sec: float) -> None:
    conf = get_ctx().config
    request_drain(reason=reason)
    app.state.shutdown_requested = True
    app.state.shutdown_reason = reason
    app.state.shutdown_drain_timeout = float(drain_timeout_sec)
    app.state.shutdown_request_id = (
        str(getattr(app.state, "shutdown_request_id", "") or "").strip()
        or _new_shutdown_request_id("core_update.shutdown")
    )
    await _emit_shutdown_event(
        "subnet.stopping",
        {
            "subnet_id": conf.subnet_id,
            "reason": reason,
        },
        drain_timeout=drain_timeout_sec,
    )
    app.state.shutdown_stopping_emitted = True
    asyncio.create_task(_request_process_shutdown(signal_delay_sec), name="core-update-shutdown")


async def _read_core_update_status_async() -> dict[str, Any]:
    status = await asyncio.to_thread(read_core_update_status)
    return status if isinstance(status, dict) else {}


async def _core_update_countdown_worker(
    app: FastAPI,
    *,
    action: str,
    target_rev: str,
    target_version: str,
    reason: str,
    countdown_sec: float,
    drain_timeout_sec: float,
    signal_delay_sec: float,
    source_policy_snapshot: dict[str, Any] | None = None,
) -> None:
    from adaos.services.source_policy import SourcePolicyError
    try:
        await asyncio.sleep(max(0.0, float(countdown_sec)))
        plan = {
            "state": "pending_restart",
            "action": action,
            "target_rev": target_rev,
            "target_version": target_version,
            "source_policy": source_policy_snapshot,
            "reason": reason,
            "created_at": time.time(),
            "expires_at": time.time() + 1800.0,
        }
        from adaos.services.core_update_admission import bind_transition_source
        await asyncio.to_thread(bind_transition_source, plan, resumed=True)
        await asyncio.to_thread(write_core_update_plan, plan)
        await write_core_update_status_async(
            {
                "state": "restarting",
                "phase": "shutdown",
                "action": action,
                "target_rev": target_rev,
                "target_version": target_version,
                "source_policy": source_policy_snapshot,
                "reason": reason,
                "drain_timeout_sec": drain_timeout_sec,
                "signal_delay_sec": signal_delay_sec,
                "message": "countdown completed; pending update written",
            }
        )
        await _run_core_update_shutdown(
            app,
            reason=reason,
            drain_timeout_sec=drain_timeout_sec,
            signal_delay_sec=signal_delay_sec,
        )
    except SourcePolicyError as exc:
        await asyncio.to_thread(clear_core_update_plan)
        await write_core_update_status_async({
            "state": "cancelled", "phase": "source_admission", "action": action,
            "target_rev": target_rev, "target_version": target_version,
            "source_policy": source_policy_snapshot, "reason": str(exc), "error": str(exc),
            "message": "source policy changed; awaiting current Root reconciliation",
            "finished_at": time.time(),
        })
    except asyncio.CancelledError:
        await write_core_update_status_async(
            {
                "state": "cancelled",
                "phase": "countdown",
                "action": action,
                "target_rev": target_rev,
                "target_version": target_version,
                "source_policy": source_policy_snapshot,
                "reason": reason,
                "drain_timeout_sec": drain_timeout_sec,
                "signal_delay_sec": signal_delay_sec,
                "message": "core update cancelled",
            }
        )
        raise


def _runtime_admin_supervisor_bases() -> list[str]:
    return supervisor_base_candidates_from_env(require_signal=True)


def _try_forward_update_to_supervisor(
    path: str,
    payload: dict[str, Any],
    *,
    action: str,
) -> dict[str, Any] | None:
    if str(os.getenv("ADAOS_RUNTIME_ADMIN_SUPERVISOR_SHIM", "1")).strip().lower() in {"0", "false", "no", "off"}:
        return None
    bases = _runtime_admin_supervisor_bases()
    if not bases:
        return None
    token = str(getattr(get_ctx().config, "token", "") or os.getenv("ADAOS_TOKEN") or "dev-local-token")
    headers = {"X-AdaOS-Token": token, "Accept": "application/json"}
    attempts: list[dict[str, str]] = []
    for base in bases:
        try:
            import requests as _requests

            response = _requests.post(
                base.rstrip("/") + path,
                headers=headers,
                json=payload,
                timeout=8.0,
            )
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict):
                data.setdefault("_served_by", "supervisor")
                return data
            return {"ok": True, "response": data, "_served_by": "supervisor"}
        except Exception as exc:
            attempts.append(
                {
                    "base": base,
                    "error_type": type(exc).__name__,
                    "error": str(exc)[:300],
                }
            )
            continue
    raise HTTPException(
        status_code=503,
        detail={
            "ok": False,
            "error": "supervisor_update_route_unavailable",
            "action": action,
            "message": "supervisor-managed runtime refused local update fallback; retry via supervisor",
            "attempts": attempts[-4:],
        },
    )


def _try_forward_update_start_to_supervisor(body: "CoreUpdateStartRequest") -> dict[str, Any] | None:
    return _try_forward_update_to_supervisor(
        "/api/supervisor/update/start",
        {
            "target_rev": str(body.target_rev or ""),
            "target_version": str(body.target_version or ""),
            "source_policy": body.source_policy,
            "reason": body.reason,
            "countdown_sec": float(body.countdown_sec),
            "drain_timeout_sec": float(body.drain_timeout_sec),
            "signal_delay_sec": float(body.signal_delay_sec),
        },
        action="update.start",
    )


def _try_forward_update_cancel_to_supervisor(body: "CoreUpdateCancelRequest") -> dict[str, Any] | None:
    return _try_forward_update_to_supervisor(
        "/api/supervisor/update/cancel",
        {"reason": body.reason},
        action="update.cancel",
    )


def _try_forward_update_rollback_to_supervisor(body: "CoreUpdateRollbackRequest") -> dict[str, Any] | None:
    return _try_forward_update_to_supervisor(
        "/api/supervisor/update/rollback",
        {
            "reason": body.reason,
            "countdown_sec": float(body.countdown_sec),
            "drain_timeout_sec": float(body.drain_timeout_sec),
            "signal_delay_sec": float(body.signal_delay_sec),
        },
        action="update.rollback",
    )


def _api_state_dir() -> Path:
    raw = get_ctx().paths.state_dir()
    path = raw() if callable(raw) else raw
    out = Path(path)
    out.mkdir(parents=True, exist_ok=True)
    return out


def _new_shutdown_request_id(prefix: str = "runtime.shutdown") -> str:
    token = str(prefix or "runtime.shutdown").strip().replace(":", ".")
    return f"{token}.{uuid.uuid4().hex}"


def _read_supervisor_forced_stop_marker() -> dict[str, Any] | None:
    from adaos.services.runtime_forced_stop import read_forced_stop_records

    raw_path = str(os.getenv("ADAOS_RUNTIME_FORCED_STOP_MARKER") or "").strip()
    if not raw_path:
        return None
    path = Path(raw_path).expanduser()
    try:
        records = read_forced_stop_records(path)
    except Exception as exc:
        return {
            "path": path,
            "valid": False,
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }
    return {"path": path, "valid": True, "records": records} if records else None


def _apply_supervisor_forced_stop_marker(
    snapshot_trust: dict[str, Any], marker: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    if marker is None:
        return snapshot_trust, False
    previous_runtime_instance_id = str(snapshot_trust.get("runtime_instance_id") or "")
    valid = marker.get("valid") is True
    payload = {}
    if valid:
        payload = next((record for record in marker["records"]
                        if not previous_runtime_instance_id or record["runtime_instance_id"] == previous_runtime_instance_id),
                       None)
        if payload is None:
            return snapshot_trust, False
    reason = "supervisor_forced_termination" if valid else "supervisor_forced_stop_marker_invalid"
    result = {
        **snapshot_trust,
        "trusted_snapshot": False,
        "reason": reason,
        "projection_status": "untrusted_rebuild",
        "supervisor_forced_stop": (
            {
                "runtime_instance_id": payload.get("runtime_instance_id"),
                "stage": payload.get("stage"),
                "marked_at": payload.get("marked_at"),
                "reason": payload.get("reason"),
            }
            if valid
            else {"status": "invalid"}
        ),
    }
    return result, True


def _consume_supervisor_forced_stop_marker(
    marker: dict[str, Any] | None, *, runtime_instance_id: str | None,
) -> None:
    from adaos.services.runtime_forced_stop import consume_forced_stop_records

    if marker is None or marker.get("valid") is not True:
        return
    path = marker.get("path")
    if not isinstance(path, Path):
        return
    try:
        consume_forced_stop_records(path, marker["records"], runtime_instance_id=runtime_instance_id)
    except (OSError, ValueError):
        logging.getLogger("adaos.application.registry_projection").warning(
            "failed to consume supervisor forced-stop marker path=%s", path,
        )


def _application_registry_projection_service():
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    return ApplicationRegistryProjection(_api_state_dir())


def _start_application_registry_projection_epoch(app: FastAPI) -> dict[str, Any] | None:
    # Require a current Application navigation profile even if opening the
    # epoch fails before a database/epoch row can be established.
    ctx = getattr(app.state, "ctx", None)
    if ctx is not None:
        ctx.application_registry_profile_required = True
    if not runtime_shared_state_write_authorized():
        return None
    service = _application_registry_projection_service()
    previous_trust = service.snapshot_trust_state(for_startup=True)
    forced_stop_marker = _read_supervisor_forced_stop_marker()
    previous_trust, forced_stop_applied = _apply_supervisor_forced_stop_marker(
        previous_trust, forced_stop_marker,
    )
    runtime = _runtime_identity_public_payload()
    committed_trust: dict[str, Any] = {}
    epoch = service.start_epoch(
        runtime_instance_id=runtime.get("runtime_instance_id"),
        previous_snapshot_trust=previous_trust,
        startup_trust_sink=committed_trust,
    )
    previous_trust = committed_trust
    payload = {
        "schema": "adaos.application.registry_projection.runtime_start.v1",
        "previous_snapshot_trust": previous_trust,
        "epoch": epoch,
    }
    app.state.application_registry_projection_epoch_id = epoch["epoch_id"]
    app.state.application_registry_projection_startup = payload
    app.state.application_registry_projection_previous_snapshot_trust = previous_trust
    app.state.application_registry_projection_forced_stop = forced_stop_applied
    app.state.application_registry_projection_seal_receipt = None
    app.state.application_registry_projection_seal_error = None
    _consume_supervisor_forced_stop_marker(forced_stop_marker, runtime_instance_id=epoch.get("runtime_instance_id"))
    return payload


def _schedule_application_navigation_preparation(app: FastAPI) -> None:
    stop = getattr(app.state, "application_navigation_stop", None)
    if stop is None or stop.is_set() or not runtime_shared_state_write_authorized():
        return

    async def prepare() -> None:
        from adaos.services.applications.lifecycle_runtime import prepare_navigation_projection

        try:
            with _StartupTimer("prepare_application_navigation"):
                result = await asyncio.to_thread(prepare_navigation_projection, app.state.ctx, cancelled=stop.is_set)
            _startup_log.info("startup Application navigation preparation result=%s", result)
        except Exception:
            _startup_log.warning("startup Application navigation preparation deferred", exc_info=True)

    app.state.application_navigation_task = asyncio.create_task(prepare(), name="application-navigation-startup")


def _seal_application_registry_projection_epoch(app: FastAPI) -> dict[str, Any] | None:
    epoch_id = str(getattr(app.state, "application_registry_projection_epoch_id", "") or "").strip()
    if not epoch_id:
        return None
    shutdown_request_id = str(getattr(app.state, "shutdown_request_id", "") or "").strip()
    if not shutdown_request_id:
        shutdown_request_id = _new_shutdown_request_id("runtime.signal")
        app.state.shutdown_request_id = shutdown_request_id
    try:
        receipt = _application_registry_projection_service().seal_epoch(
            epoch_id,
            shutdown_request_id=shutdown_request_id,
            shutdown_reason=str(getattr(app.state, "shutdown_reason", "signal") or "signal"),
            shutdown_scope=str(getattr(app.state, "shutdown_lifecycle_scope", "subnet") or "subnet"),
            verification_budget_s=1.0,
        )
        app.state.application_registry_projection_seal_receipt = receipt
        app.state.application_registry_projection_seal_error = None
        return receipt
    except Exception as exc:
        error = {"error_type": type(exc).__name__, "error": str(exc)[:500]}
        app.state.application_registry_projection_seal_error = error
        logging.getLogger("adaos.application.registry_projection").warning(
            "failed to seal Application registry projection epoch",
            exc_info=True,
        )
        return None


def _restart_marker_path_from_base(base_url: str | None) -> Path | None:
    raw = str(base_url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    host = str(parsed.hostname or "").strip()
    port = int(parsed.port or 0)
    if not host or port <= 0:
        return None
    safe_host = host.replace(":", "_").replace("/", "_").replace("\\", "_")
    root = _api_state_dir() / "api"
    root.mkdir(parents=True, exist_ok=True)
    return root / f"restart-{safe_host}-{port}.json"


def _consume_restart_marker(base_url: str | None) -> dict[str, Any] | None:
    path = _restart_marker_path_from_base(base_url)
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass
        return None
    try:
        path.unlink(missing_ok=True)
    except Exception:
        pass
    if not isinstance(data, dict):
        return None
    try:
        expires_at = float(data.get("expires_at") or 0.0)
    except Exception:
        expires_at = 0.0
    if expires_at and time.time() > expires_at:
        return None
    return data


def _mount_browser_assets_static(app: FastAPI) -> None:
    try:
        publish_system_resource_descriptors(ctx=_get_ctx())
        if any(str(getattr(route, "path", "") or "") == "/assets" for route in getattr(app, "routes", ())):
            return
        app.mount(
            "/assets",
            BrowserAssetStaticFiles(directory=str(static_assets_directory(_get_ctx())), check_dir=False),
            name="adaos-browser-assets",
        )
    except Exception:
        logging.getLogger("adaos.api.server").debug("failed to mount browser assets static directory", exc_info=True)


@asynccontextmanager
async def _runtime_context(app: FastAPI):
    from adaos.adapters.db.access_link_store import require_indexed_access_controller

    # An old Supervisor must reject this candidate *before* prewarm becomes
    # ready, not after retiring its legacy writer during promotion.
    require_indexed_access_controller()
    # Runtime internals remain lazy so AgentContext initialization completes
    # before gateway and subnet modules resolve their dependencies.
    from adaos.services.yjs.gateway import start_y_server, stop_y_server
    from adaos.services.subnet.runtime import start_subnet_p2p, stop_subnet_p2p

    # 3.5) сохранить ссылки на контекст/шину в state для внешних компонентов
    try:
        app.state.ctx = _get_ctx()
        app.state.bus = app.state.ctx.bus
        app.state.shutdown_requested = False
        app.state.shutdown_reason = "signal"
        app.state.shutdown_drain_timeout = _DEFAULT_SHUTDOWN_DRAIN_SEC
        app.state.shutdown_lifecycle_scope = "subnet"
        app.state.shutdown_request_id = None
        app.state.shutdown_stopping_emitted = False
        app.state.runtime_promotion_lock = asyncio.Lock()
        app.state.runtime_boot_readiness = {
            "state": "initializing",
            "ready": False,
            "started_at": None,
            "completed_at": None,
            "error_type": None,
        }
        app.state.skill_runtime_migration_started = False
        app.state.skill_runtime_migration_deferred_for_promotion = False
        app.state.skill_runtime_migration_start_task = None
        reset_runtime_lifecycle()
        from adaos.services.node_departure import restore_departure_drain
        restore_departure_drain()
        app.state.core_update_task = None
        app.state.core_update_reconcile_task = None
        app.state.artifact_delayed_verification_task = None
        app.state.restart_marker = _consume_restart_marker(os.getenv("ADAOS_SELF_BASE_URL"))
        app.state.status_registry = app.state.ctx.status_registry

        # Public OAuth ingress acknowledges only after Core has durably stored
        # the encrypted delivery.  Resume any accepted delivery outside the
        # startup critical path; provider I/O must never delay first paint.
        from adaos.apps.api.provider_oauth import (
            schedule_pending_oauth_ingress_recovery,
        )

        schedule_pending_oauth_ingress_recovery(app.state.ctx)
    except Exception:
        pass

    # Import the old access registry exactly once before this runtime can
    # accept browser/control work. Passive candidates may only observe an
    # already initialized store; they must not migrate shared authority.
    if runtime_shared_state_write_authorized():
        from adaos.adapters.db.access_link_store import initialize_access_link_store

        with _StartupTimer("initialize_access_link_store"):
            await asyncio.to_thread(initialize_access_link_store)

    try:
        with _StartupTimer("application_registry_projection_epoch_open"):
            _start_application_registry_projection_epoch(app)
    except Exception:
        logging.getLogger("adaos.application.registry_projection").warning(
            "failed to open Application registry projection epoch",
            exc_info=True,
        )

    try:
        from adaos.services.runtime_executor import install_runtime_default_executor

        with _StartupTimer("prewarm_runtime_default_executor"):
            app.state.runtime_default_executor = await install_runtime_default_executor()
    except Exception:
        logging.getLogger("adaos.api.server").warning(
            "failed to prewarm runtime default executor",
            exc_info=True,
        )

    app.state.application_navigation_stop = threading.Event()
    app.state.application_navigation_task = None
    _schedule_application_navigation_preparation(app)

    background_boot = _background_boot_enabled()

    # 3.6) стартуем RouterService с локальной шиной
    _mount_browser_assets_static(app)

    router_service = RouterService(
        eventbus=app.state.bus,
        base_dir=app.state.ctx.paths.base_dir(),
        hub_restarted=bool(app.state.restart_marker),
        runtime_ready=lambda: is_ready() and not is_draining(),
    )
    app.state.router_service = router_service
    from adaos.services.conversation_delivery import DeliveryWorker

    delivery_worker = DeliveryWorker(app.state.bus)
    app.state.conversation_delivery_worker = delivery_worker
    # Periodic liveness staler (hub only)
    staler_task = None
    event_loop_lag_task: asyncio.Task[Any] | None = None
    if _runtime_event_loop_lag_monitor_enabled():
        event_loop_lag_task = asyncio.create_task(
            _runtime_event_loop_lag_monitor(),
            name="runtime-event-loop-lag-monitor",
        )
    app.state.runtime_event_loop_lag_task = event_loop_lag_task
    event_loop_watchdog = None
    if _runtime_event_loop_watchdog_enabled():
        from adaos.services.runtime_event_loop_watchdog import (
            RuntimeEventLoopWatchdog,
            RuntimeEventLoopWatchdogConfig,
        )

        event_loop_watchdog = RuntimeEventLoopWatchdog(
            loop=asyncio.get_running_loop(),
            loop_thread_id=threading.get_ident(),
            config=RuntimeEventLoopWatchdogConfig(
                interval_sec=_runtime_event_loop_watchdog_interval_sec(),
                threshold_ms=_runtime_event_loop_lag_threshold_ms(),
                report_interval_sec=_runtime_event_loop_watchdog_report_interval_sec(),
            ),
        )
        event_loop_watchdog.start()
    app.state.runtime_event_loop_watchdog = event_loop_watchdog
    from adaos.services.realtime_sidecar import RealtimeSidecarDiagMonitor

    sidecar_diag_monitor = RealtimeSidecarDiagMonitor()
    sidecar_diag_monitor.start()
    app.state.sidecar_diag_monitor = sidecar_diag_monitor
    from adaos.services.runtime_pressure import RuntimePressureMonitor
    pressure_monitor = RuntimePressureMonitor(observe_event_loop=_runtime_event_loop_lag_monitor_enabled(),
                                              shared_state_dir=Path(get_ctx().paths.state_dir()))
    pressure_monitor.start()
    app.state.runtime_pressure_monitor = pressure_monitor
    if runtime_shared_state_write_authorized():
        await _restore_runtime_incidents()
    process_activity_task = asyncio.create_task(
        _runtime_process_activity_monitor(),
        name="runtime-process-activity-monitor",
    )
    app.state.runtime_process_activity_task = process_activity_task

    # 4) поднимаем наблюдатель и выполняем boot-последовательность
    with _StartupTimer("start_observer"):
        await start_observer()
    # Start Yjs websocket server background task
    try:
        from adaos.services.yjs.gateway_ws import prewarm_realtime_attachment_dependencies
        with _StartupTimer("prewarm_realtime_attachment_dependencies"):
            await asyncio.to_thread(prewarm_realtime_attachment_dependencies)
        with _StartupTimer("start_y_server"):
            await start_y_server()
    except Exception:
        logging.getLogger("adaos.yjs.gateway").warning("failed to start Yjs websocket server", exc_info=True)
    # Start router early so ui.notify/ui.say from boot sequence are routed.
    if runtime_transition_role() != "candidate":
        await asyncio.to_thread(delivery_worker.start)
    try:
        with _StartupTimer("start_router_service"):
            if background_boot:
                await router_service.start(background_registry=True)
            else:
                await router_service.start()
    except Exception:
        pass
    try:
        conf = get_ctx().config
        advertised_base = str(os.getenv("ADAOS_SELF_BASE_URL") or "").strip()
        if advertised_base and str(getattr(conf, "role", "") or "").strip().lower() == "hub":
            if str(getattr(conf, "hub_url", "") or "").strip() != advertised_base:
                conf.hub_url = advertised_base
                save_config(conf)
    except Exception:
        pass
    boot_task: asyncio.Task[Any] | None = None
    app.state.runtime_boot_task = None
    app.state.runtime_startup_tail_tasks = []
    if background_boot:
        boot_task = asyncio.create_task(_run_boot_sequence_logged(app), name="runtime-boot-sequence")
        app.state.runtime_boot_task = boot_task
    else:
        await _run_boot_sequence_logged(app)

    async def _wait_for_runtime_boot_task() -> None:
        task = getattr(app.state, "runtime_boot_task", None)
        if task is None:
            return
        try:
            await task
        except Exception:
            pass

    def _schedule_startup_tail(coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        try:
            app.state.runtime_startup_tail_tasks.append(task)
        except Exception:
            pass
        return task

    async def _reconcile_conversation_interactions_logged() -> None:
        try:
            from adaos.services.conversation_interactions import (
                reconcile_interactions_after_restart,
            )
            from adaos.services.workflow_execution import (
                reconcile_workflow_interaction_dispatches,
            )
            from adaos.services.conversation_store import apply_interaction_retention
            from adaos.services.artifact_subscription_update import (
                reconcile_qualified_runtime_update_interaction_dispatches,
            )

            with _StartupTimer("reconcile_conversation_interactions"):
                result = await asyncio.to_thread(reconcile_interactions_after_restart)
                dispatch_result = await asyncio.to_thread(
                    reconcile_workflow_interaction_dispatches
                )
                retention_result = await asyncio.to_thread(
                    apply_interaction_retention,
                    limit=1000,
                )
                await _wait_for_runtime_boot_task()
                artifact_dispatch_result = (
                    await reconcile_qualified_runtime_update_interaction_dispatches(
                        get_ctx(),
                        limit=100,
                    )
                )
            if not result.get("complete"):
                logging.getLogger("adaos.conversation.interactions").warning(
                    "interaction restart reconciliation reached its bounded scan limit"
                )
            if not dispatch_result.get("complete") or dispatch_result.get("errors"):
                logging.getLogger("adaos.conversation.interactions").warning(
                    "interaction dispatch reconciliation remains incomplete: %s",
                    {
                        "complete": dispatch_result.get("complete"),
                        "errors": dispatch_result.get("errors"),
                        "reconciliation_required": dispatch_result.get(
                            "reconciliation_required"
                        ),
                    },
                )
            if retention_result.get("preserved_active"):
                logging.getLogger("adaos.conversation.interactions").info(
                    "interaction retention preserved %s active or effect-ambiguous obligations",
                    retention_result.get("preserved_active"),
                )
            if (
                not artifact_dispatch_result.get("complete")
                or artifact_dispatch_result.get("errors")
            ):
                logging.getLogger("adaos.conversation.interactions").warning(
                    "artifact update dispatch reconciliation remains incomplete: %s",
                    {
                        "complete": artifact_dispatch_result.get("complete"),
                        "errors": artifact_dispatch_result.get("errors"),
                        "waiting": artifact_dispatch_result.get(
                            "waiting_dispatch_ids"
                        ),
                    },
                )
        except Exception:
            logging.getLogger("adaos.conversation.interactions").warning(
                "interaction restart reconciliation failed",
                exc_info=True,
            )

    # Expiry is authoritative on the server. Keep reconciliation off the cold
    # bootstrap critical path while ensuring stale buttons cannot survive a
    # process restart merely because no user submits them immediately.
    _schedule_startup_tail(
        _reconcile_conversation_interactions_logged(),
        name="runtime-reconcile-conversation-interactions",
    )

    async def _reconcile_semantic_options() -> None:
        await _wait_for_runtime_boot_task()
        if get_ctx().config.role != "hub" or not runtime_shared_state_write_authorized():
            return
        from adaos.services.builder.semantic_options import reconcile_dispatches

        try:
            delay = await asyncio.to_thread(reconcile_dispatches)
            if delay:
                await asyncio.sleep(min(31.0, delay + 0.1))
                await asyncio.to_thread(reconcile_dispatches)
        except Exception:
            logging.getLogger("adaos.conversation.interactions").warning(
                "semantic option restart reconciliation failed", exc_info=True,
            )

    _schedule_startup_tail(_reconcile_semantic_options(), name="runtime-reconcile-semantic-options")

    async def _dispatch_work_plans() -> None:
        await _wait_for_runtime_boot_task()
        ctx = get_ctx()
        if ctx.config.role != "hub":
            return
        from adaos.services.builder.automation import BuilderAutomationService
        from adaos.services.builder.work_plan_events import relay_work_plan_change
        from adaos.services.builder.work_plans import BuilderWorkPlans

        subnet = str(ctx.config.subnet_id_value).removeprefix("subnet:")
        plans = BuilderWorkPlans(ctx.paths.state_dir(), "subnet:" + subnet)
        automation = None
        last_notification = None
        while True:
            if not is_draining() and runtime_shared_state_write_authorized() and (plans.state_dir / "builder" / "work_plans").is_dir():
                try:
                    last_notification = await asyncio.to_thread(
                        relay_work_plan_change, plans.state_dir, ctx.bus, last_notification)
                except Exception:
                    logging.getLogger("adaos.builder.work_plans").exception("work-plan notification failed")
                try:
                    if automation is None:
                        automation = await asyncio.to_thread(BuilderAutomationService.from_context)
                    await asyncio.to_thread(plans.dispatch_pending, automation)
                except Exception:
                    logging.getLogger("adaos.builder.work_plans").exception("work-plan dispatch reconciliation failed")
            await asyncio.sleep(15)

    _schedule_startup_tail(_dispatch_work_plans(), name="runtime-builder-work-plans")

    async def _recover_personal_inference() -> None:
        await _wait_for_runtime_boot_task()
        ctx = get_ctx()
        if ctx.config.role != "hub":
            return

        def resume_queue() -> None:
            from adaos.services.ai.service import ai_service

            ai_service(ctx, existing_only=True)

        # A standby must leave the active slot's durable queue with its owner.
        while not is_draining():
            if runtime_shared_state_write_authorized():
                await asyncio.to_thread(resume_queue)
                return
            await asyncio.sleep(5)

    _schedule_startup_tail(_recover_personal_inference(), name="runtime-personal-inference-recovery")

    async def _recover_builder_reviews() -> None:
        from adaos.services.builder.prototype_review_actions import reconcile as reconcile_prototype_reviews
        from adaos.services.component_updates import ComponentUpdateService
        await _wait_for_runtime_boot_task()
        ctx = get_ctx()
        if ctx.config.role != "hub":
            return
        service = ComponentUpdateService(ctx.paths.state_dir())
        recover = True
        while True:
            if not is_draining() and runtime_shared_state_write_authorized():
                try:
                    await asyncio.to_thread(service.prepare_current_metadata)
                except Exception:
                    logging.getLogger("adaos.builder.reviews").warning(
                        "Current component metadata projection preparation will retry", exc_info=True,
                    )
                try:
                    await asyncio.to_thread(service.reconcile_trial_reviews, ctx, recover=recover)
                    recover = False
                except Exception:
                    logging.getLogger("adaos.builder.reviews").exception("Trial review recovery will retry")
                try:
                    await asyncio.to_thread(reconcile_prototype_reviews, ctx)
                except Exception:
                    logging.getLogger("adaos.builder.reviews").exception("Prototype review recovery will retry")
            await asyncio.sleep(30)

    _schedule_startup_tail(_recover_builder_reviews(), name="runtime-builder-review-delivery")

    async def _deliver_development_reports() -> None:
        from adaos.services.applications import get_development_report_service
        from adaos.services.applications.development_reports import DevelopmentReportStore
        from adaos.services.applications.report_verification_notices import publish_local_ticket_reviews
        from adaos.services.development_tickets import DevelopmentTicketService

        await _wait_for_runtime_boot_task()
        ctx = get_ctx()
        if ctx.config.role != "hub":
            return
        subnet = str(ctx.config.subnet_id)
        store = DevelopmentReportStore(Path(ctx.paths.state_dir()), subnet_ref="subnet:" + subnet.removeprefix("subnet:"))

        def deliver():
            tickets = DevelopmentTicketService(state_dir=store.state_dir).list_tickets(status="resolved", limit=100)
            if tickets:
                publish_local_ticket_reviews(ctx, subnet_ref=store.subnet_ref, tickets=tickets)
            saved = store.read()
            if not (saved["reports"] or saved["intakes"] or saved["outbox"]):
                return
            service = get_development_report_service()
            service.reconcile_report_status(limit=50)
            service.reconcile_planned_tickets(limit=50)
            service.flush_outbox(limit=50)
            service.receive(limit=50)

        while True:
            if not is_draining() and runtime_shared_state_write_authorized():
                try:
                    await asyncio.to_thread(deliver)
                except Exception:
                    logging.getLogger("adaos.development_reports").debug("Report delivery will retry", exc_info=True)
            await asyncio.sleep(30)

    _schedule_startup_tail(_deliver_development_reports(), name="runtime-development-report-delivery")

    async def _restore_trial_permission_projections() -> None:
        await _wait_for_runtime_boot_task()
        try:
            if get_ctx().config.role != "hub" or not runtime_shared_state_write_authorized():
                return
            from adaos.services.development_tickets import DevelopmentTicketService

            await asyncio.to_thread(DevelopmentTicketService().restore_ticket_pending_actions)
        except Exception:
            logging.getLogger("adaos.development_tickets").warning(
                "Dev Ticket pending actions could not be restored at startup", exc_info=True,
            )

    _schedule_startup_tail(
        _restore_trial_permission_projections(),
        name="runtime-restore-trial-permission-projections",
    )

    async def _reconcile_fenced_service_recovery_actions_logged() -> None:
        await _wait_for_runtime_boot_task()
        logger = logging.getLogger("adaos.skill.service.runtime")
        try:
            ctx = get_ctx()
            if ctx.config.role != "hub" or not runtime_shared_state_write_authorized():
                return
            from adaos.services.skill.service_recovery import reconcile_fenced_service_recovery_actions
            from adaos.services.yjs.webspace import default_webspace_id

            result = await reconcile_fenced_service_recovery_actions(ctx, webspace_id=default_webspace_id())
            if result["candidates"]:
                logger.info("historical service restart requests reconciled: %s", result)
        except Exception:
            logger.warning("historical service restart requests could not be reconciled", exc_info=True)

    _schedule_startup_tail(
        _reconcile_fenced_service_recovery_actions_logged(),
        name="runtime-reconcile-fenced-service-restart-requests",
    )

    async def _reconcile_legacy_compatibility_actions_logged() -> None:
        """Retire obsolete generic compatibility decisions after boot.

        Receiver ownership and exact package identity are unavailable before
        runtime handlers have loaded. Keep this bounded migration outside the
        cold-start path and wait for the boot task before collecting evidence.
        """

        await _wait_for_runtime_boot_task()
        barrier = await _wait_for_first_paint_before_post_ready_prewarm(
            minimum_delay_sec=1.0,
        )
        if barrier == "first_paint_observed":
            app.state.runtime_package_provenance_reconciliation = {
                "ok": None,
                "state": "deferred",
                "reason": "interactive_first_paint_observed",
            }
            app.state.runtime_compatibility_reconciliation = {
                "ok": None,
                "state": "deferred",
                "reason": "interactive_first_paint_observed",
            }
            return
        try:
            from adaos.services.development_tickets import (
                DevelopmentTicketService,
            )
            from adaos.services.runtime_compatibility import (
                reconcile_active_runtime_package_provenance,
            )
            from adaos.services.yjs.webspace import default_webspace_id

            ticket_service = DevelopmentTicketService()
            with _StartupTimer("reconcile_runtime_package_provenance"):
                provenance = await asyncio.to_thread(
                    reconcile_active_runtime_package_provenance,
                    ctx=get_ctx(),
                    limit=100,
                )
            app.state.runtime_package_provenance_reconciliation = provenance
            logger = logging.getLogger("adaos.runtime_compatibility")
            if provenance.get("errors") or not provenance.get("complete"):
                logger.warning(
                    "runtime package provenance reconciliation remains incomplete: %s",
                    {
                        "complete": provenance.get("complete"),
                        "scanned": provenance.get("scanned"),
                        "adopted": provenance.get("adopted"),
                        "errors": provenance.get("errors"),
                    },
                )
            with _StartupTimer("reconcile_legacy_compatibility_actions"):
                result = await ticket_service.reconcile_legacy_compatibility_pending_action_cohort(
                    ctx=get_ctx(),
                    webspace_id=default_webspace_id(),
                    limit=100,
                    apply=True,
                    execute_recovery=True,
                    create_builder_handoff=True,
                )
            app.state.runtime_compatibility_reconciliation = result
            if result.get("errors") or not result.get("complete"):
                logger.warning(
                    "legacy compatibility reconciliation remains incomplete: %s",
                    {
                        "complete": result.get("complete"),
                        "candidate_count": result.get("candidate_count"),
                        "group_count": result.get("group_count"),
                        "errors": result.get("errors"),
                    },
                )
            elif result.get("candidate_count"):
                logger.info(
                    "legacy compatibility reconciliation completed candidates=%s groups=%s",
                    result.get("candidate_count"),
                    result.get("group_count"),
                )
        except Exception:
            logging.getLogger("adaos.runtime_compatibility").warning(
                "legacy compatibility reconciliation failed",
                exc_info=True,
            )

    _schedule_startup_tail(
        _reconcile_legacy_compatibility_actions_logged(),
        name="runtime-reconcile-legacy-compatibility-actions",
    )

    # Keep the local capacity projection in sync with optional native deps
    # (vosk/pyttsx3), so other components can see IO availability without importing native libs.
    async def _refresh_native_io_capacity_logged(*, wait_for_boot: bool = False) -> None:
        if wait_for_boot:
            await _wait_for_runtime_boot_task()
        try:
            from adaos.services.capacity import refresh_native_io_capacity

            with _StartupTimer("refresh_native_io_capacity"):
                await asyncio.to_thread(refresh_native_io_capacity)
        except Exception:
            pass

    if background_boot:
        _schedule_startup_tail(
            _refresh_native_io_capacity_logged(wait_for_boot=True),
            name="runtime-refresh-native-io-capacity",
        )
    else:
        await _refresh_native_io_capacity_logged()
    try:
        with _StartupTimer("start_subnet_p2p"):
            await start_subnet_p2p(app)
    except Exception:
        pass
    # hub: seed self node into directory (base_url + capacity)
    async def _seed_subnet_directory_logged(*, wait_for_boot: bool = False) -> None:
        if wait_for_boot:
            await _wait_for_runtime_boot_task()
        try:
            with _StartupTimer("seed_subnet_directory"):
                def _seed_subnet_directory() -> None:
                    conf = get_ctx().config
                    from adaos.services.registry.subnet_directory import get_directory

                    directory = get_directory()
                    base_url = os.environ.get("ADAOS_SELF_BASE_URL")
                    node_item = {
                        "node_id": conf.node_id,
                        "subnet_id": conf.subnet_id,
                        "hostname": platform.node(),
                        "roles": [conf.role],
                        "base_url": base_url,
                        "capacity": get_local_capacity(),
                    }
                    directory.on_register(node_item)

                await asyncio.to_thread(_seed_subnet_directory)
        except Exception:
            pass

    if background_boot:
        _schedule_startup_tail(
            _seed_subnet_directory_logged(wait_for_boot=True),
            name="runtime-seed-subnet-directory",
        )
    else:
        await _seed_subnet_directory_logged()

    # 4.5) Hub-only: detect Telegram binding on Root for this subnet and expose IO telegram in capacity.
    tg_enabled = False
    try:
        conf = get_ctx().config
        if conf.role == "hub" and conf.subnet_id:
            ctx = _get_ctx()
            api_base = getattr(ctx.settings, "api_base", DEFAULT_PUBLIC_ROOT_BASE_URL)
            import requests as _requests

            link_url = f"{api_base.rstrip('/')}/io/tg/pair/link"
            def _safe_get() -> tuple[int, dict[str, Any] | None, str]:
                # requests is sync; never run it on the asyncio event loop thread.
                # Also ignore environment proxy vars (HTTP_PROXY/HTTPS_PROXY), which can otherwise
                # cause long stalls in urllib3 proxy tunneling on some Windows setups.
                sess = _requests.Session()
                try:
                    try:
                        sess.trust_env = False
                    except Exception:
                        pass
                    resp = sess.get(link_url, params={"hub_id": conf.subnet_id}, timeout=(1.5, 1.5))
                    try:
                        js = resp.json() if resp.status_code == 200 else None
                    except Exception:
                        js = None
                    try:
                        txt = (resp.text or "")[:300]
                    except Exception:
                        txt = ""
                    return int(resp.status_code or 0), js if isinstance(js, dict) else None, txt
                finally:
                    try:
                        sess.close()
                    except Exception:
                        pass

            try:
                with _StartupTimer("telegram_binding_probe"):
                    status, js, body_txt = await asyncio.to_thread(_safe_get)
            except Exception as e:
                status = 0
                js = None
                body_txt = f"{type(e).__name__}: {e}"
                logging.getLogger("adaos.io.telegram").warning(
                    "telegram binding probe request failed",
                    extra={"hub_id": conf.subnet_id, "url": link_url, "error_type": type(e).__name__, "error": str(e)},
                )
            link_ok = False
            try:
                link_ok = status == 200 and (js or {}).get("ok")
            except Exception:
                link_ok = False
            if not link_ok:
                try:
                    set_integration_readiness(
                        "telegram",
                        status=ReadinessStatus.DEGRADED,
                        summary="telegram binding not found or root link probe failed",
                        details={"hub_id": conf.subnet_id, "url": link_url, "status": status, "body": body_txt},
                    )
                except Exception:
                    pass
                try:
                    logging.getLogger("adaos.io.telegram").warning(
                        "telegram binding not found or unreachable",
                        extra={"hub_id": conf.subnet_id, "url": link_url, "status": status, "body": body_txt},
                    )
                except Exception:
                    pass
            if link_ok:
                # install telegram IO into capacity and refresh directory snapshot for this node
                def _install_telegram_capacity() -> None:
                    install_io_in_capacity("telegram", ["text", "lang:ru", "lang:en"], priority=60)
                    try:
                        from adaos.services.registry.subnet_directory import get_directory as _get_dir

                        cap = get_local_capacity()
                        _get_dir().repo.replace_io_capacity(conf.node_id, cap.get("io") or [])
                    except Exception:
                        pass

                await asyncio.to_thread(_install_telegram_capacity)
                await _observe_telegram_startup_delivery(
                    app, settings=ctx.settings, subnet_id=conf.subnet_id,
                    api_base=api_base, link_url=link_url,
                )
                tg_enabled = True
    except Exception:
        try:
            if tg_enabled:
                set_integration_readiness(
                    "telegram",
                    status=ReadinessStatus.DEGRADED,
                    summary="telegram startup probe aborted by an unexpected exception",
                    details={},
                )
        except Exception:
            pass
        pass
    app.state.selected_trial_runtime_prewarm = {
        "ok": None,
        "state": "scheduled",
        "warmed": [],
    }
    app.state.selected_application_authority_prewarm = {
        "ok": None,
        "state": "scheduled",
        "warmed": [],
    }
    _schedule_startup_tail(
        _run_post_ready_selected_runtime_prewarm(app),
        name="post-ready-selected-runtime-prewarm",
    )
    app.state.interactive_home_read_model_prewarm = {
        "ok": None,
        "state": "scheduled",
    }
    _schedule_startup_tail(
        _run_post_ready_interactive_home_read_model_prewarm(app),
        name="post-ready-interactive-home-read-model-prewarm",
    )
    # Room warmup follows the selected-runtime post-ready gate. Starting it
    # independently after a fixed one-second delay made a cold ystore scan
    # compete with the first browser even when every other prewarm deferred.
    app.state.selected_yjs_room_prewarm = {"ok": None, "state": "scheduled", "warmed": []}

    # Start directory staler on hub to mark nodes offline after TTL
    try:
        conf = get_ctx().config
        if conf.role == "hub":
            import asyncio as _asyncio

            async def _staler():
                directory = get_directory()

                def _tick_directory() -> None:
                    try:
                        directory.on_heartbeat(conf.node_id, None)
                    except Exception:
                        pass
                    try:
                        directory.mark_stale_if_expired(45.0)
                    except Exception:
                        pass

                while True:
                    await _asyncio.to_thread(_tick_directory)
                    await _asyncio.sleep(5.0)

            staler_task = _asyncio.create_task(_staler(), name="subnet-directory-staler")
        else:
            # member: periodically fetch snapshot from hub and ingest locally
            import asyncio as _asyncio
            import requests as _requests

            async def _pull_snapshot():
                directory = get_directory()
                while True:
                    try:
                        if conf.hub_url:
                            url = f"{conf.hub_url.rstrip('/')}/api/subnet/nodes"
                            r = await _asyncio.to_thread(
                                _requests.get,
                                url,
                                headers={"X-AdaOS-Token": conf.token or "dev-local-token"},
                                timeout=3.0,
                            )
                            if r.status_code == 200:
                                payload = r.json() or {}
                                directory.ingest_snapshot(payload.get("nodes") or [])
                    except Exception:
                        pass
                    await _asyncio.sleep(10.0)

            staler_task = _asyncio.create_task(_pull_snapshot(), name="subnet-directory-snapshot-puller")
    except Exception:
        pass

    try:
        conf = get_ctx().config
        if (
            str(getattr(conf, "role", "") or "").strip().lower() == "hub"
            and bool(getattr(conf, "core_update_enabled", True))
        ):
            from adaos.services.root.core_update_sync import (
                run_hub_core_update_reconcile_loop,
            )

            app.state.core_update_reconcile_task = asyncio.create_task(
                run_hub_core_update_reconcile_loop(conf),
                name="hub-core-update-release-reconcile",
            )
    except Exception:
        logging.getLogger("adaos.hub-io").warning(
            "failed to start periodic core update reconciliation",
            exc_info=True,
        )

    try:
        app.state.skill_runtime_migration_start_task = asyncio.create_task(
            _run_post_boot_skill_runtime_migration(app, reason="core_update_post_boot"),
            name="post-boot-skill-runtime-migration",
        )
    except Exception:
        logging.getLogger("adaos.skill.runtime_migration").warning(
            "failed to create post-boot skill runtime migration gate",
            exc_info=True,
        )

    try:
        app.state.artifact_delayed_verification_task = asyncio.create_task(
            _artifact_delayed_verification_worker(get_ctx()),
            name="artifact-delayed-verification",
        )
    except Exception:
        logging.getLogger("adaos.artifact.activation").warning(
            "failed to start delayed artifact verification worker",
            exc_info=True,
        )

    app.state.webspace_materialization_hydration_task = _schedule_startup_tail(
        _run_post_ready_catalog_and_materialization_prewarm(app),
        name="post-ready-catalog-materialization-prewarm",
    )
    from adaos.services.applications.federated_catalog_sync import run_root_catalog_refresh

    _schedule_startup_tail(run_root_catalog_refresh(get_ctx()), name="root-application-catalog-refresh")

    from adaos.services.node_maintenance import from_context as maintenance_from_context
    from adaos.services.node_maintenance.worker import ensure_worker, stop_worker
    maintenance_service = maintenance_from_context()
    if runtime_shared_state_write_authorized():
        ensure_worker(maintenance_service)

    try:
        yield
    finally:
        app.state.application_navigation_stop.set()
        await _cancel_background_task(app.state.application_navigation_task)
        sidecar_diag_monitor.stop()
        app.state.sidecar_diag_monitor = None
        await asyncio.to_thread(stop_worker, maintenance_service)
        try:
            watchdog = getattr(app.state, "runtime_event_loop_watchdog", None)
            if watchdog is not None:
                await asyncio.to_thread(watchdog.stop)
        finally:
            app.state.runtime_event_loop_watchdog = None
        try:
            await _cancel_background_task(getattr(app.state, "skill_runtime_migration_start_task", None))
        finally:
            app.state.skill_runtime_migration_start_task = None
        try:
            await _cancel_background_task(getattr(app.state, "core_update_reconcile_task", None))
        finally:
            app.state.core_update_reconcile_task = None
        try:
            from adaos.services.skill.runtime_migration_worker import cancel_background_migration

            await cancel_background_migration()
        except Exception:
            pass
        try:
            for task in list(getattr(app.state, "runtime_startup_tail_tasks", ()) or ()):
                await _cancel_background_task(task)
        finally:
            app.state.runtime_startup_tail_tasks = []
        try:
            await _cancel_background_task(
                getattr(app.state, "promoted_materialization_commit_task", None)
            )
        finally:
            app.state.promoted_materialization_commit_task = None
        try:
            await _cancel_background_task(getattr(app.state, "runtime_boot_task", None))
        finally:
            app.state.runtime_boot_task = None
        try:
            await _cancel_background_task(getattr(app.state, "runtime_event_loop_lag_task", None))
        finally:
            app.state.runtime_event_loop_lag_task = None
        pressure_monitor = getattr(app.state, "runtime_pressure_monitor", None)
        if pressure_monitor is not None:
            await asyncio.to_thread(pressure_monitor.stop)
            app.state.runtime_pressure_monitor = None
        try:
            await _cancel_background_task(getattr(app.state, "runtime_process_activity_task", None))
        finally:
            app.state.runtime_process_activity_task = None
        try:
            await _cancel_background_task(
                getattr(app.state, "artifact_delayed_verification_task", None)
            )
        finally:
            app.state.artifact_delayed_verification_task = None
        try:
            conf = get_ctx().config
            if (
                _shutdown_emits_subnet_lifecycle(app)
                and not getattr(app.state, "shutdown_stopping_emitted", False)
            ):
                await _emit_shutdown_event(
                    "subnet.stopping",
                    {
                        "subnet_id": conf.subnet_id,
                        "reason": getattr(app.state, "shutdown_reason", "signal"),
                    },
                    drain_timeout=float(getattr(app.state, "shutdown_drain_timeout", _DEFAULT_SHUTDOWN_DRAIN_SEC)),
                )
                app.state.shutdown_stopping_emitted = True
        except Exception:
            pass
        await stop_observer()
        # Stop ypy-websocket background server so it does not keep the process alive.
        try:
            await stop_y_server()
        except Exception:
            pass
        if runtime_shared_state_write_authorized():
            from adaos.services.incident_registry import persist_incident_registry

            try:
                await asyncio.to_thread(persist_incident_registry)
            except Exception:
                _runtime_log.warning("runtime incident registry persistence failed", exc_info=True)
        # On graceful shutdown, notify Telegram and UI if enabled
        try:
            if (
                _shutdown_emits_subnet_lifecycle(app)
                and tg_enabled
                and str(getattr(app.state, "shutdown_reason", "signal") or "signal") != "cli.restart"
            ):
                conf = get_ctx().config
                ctx = _get_ctx()
                api_base = getattr(ctx.settings, "api_base", DEFAULT_PUBLIC_ROOT_BASE_URL)
                try:
                    from adaos.sdk.data.i18n import _ as _t

                    text = _t("subnet.stopped")
                except Exception:
                    text = "subnet.stopped"
                import requests as _requests

                alias = display_subnet_alias(
                    load_subnet_alias(subnet_id=conf.subnet_id) or getattr(get_ctx().settings, "default_hub", None),
                    conf.subnet_id,
                )
                prefixed_text = f"[{alias}]: {text}" if alias else text
                # Try routed notify first if router is running.
                routed = False
                try:
                    if getattr(router_service, "_started", False):
                        ctx.bus.publish(
                            DomainEvent(
                                type="ui.notify",
                                payload={"text": prefixed_text},
                                source="api",
                                ts=time.time(),
                            )
                        )
                        routed = True
                except Exception:
                    routed = False
                if not routed:
                    r3 = _requests.post(
                        f"{api_base.rstrip('/')}/io/tg/send",
                        json={"hub_id": conf.subnet_id, "text": prefixed_text},
                        timeout=2.5,
                    )
                    if r3.status_code not in (200, 201, 202):
                        logging.getLogger("adaos.router").warning(
                            "telegram broadcast (subnet.stopped) failed",
                            extra={"hub_id": conf.subnet_id, "status": r3.status_code},
                        )
        except Exception:
            pass
        try:
            if _shutdown_emits_subnet_lifecycle(app):
                conf = get_ctx().config
                await _emit_shutdown_event(
                    "subnet.stopped",
                    {
                        "subnet_id": conf.subnet_id,
                        "reason": getattr(app.state, "shutdown_reason", "signal"),
                    },
                    drain_timeout=float(getattr(app.state, "shutdown_drain_timeout", _DEFAULT_SHUTDOWN_DRAIN_SEC)),
                )
        except Exception:
            pass
        try:
            delivery_worker.stop()
            await router_service.stop()
        except Exception:
            pass
        try:
            if staler_task:
                staler_task.cancel()
        except Exception:
            pass
        try:
            await stop_subnet_p2p(app)
        except asyncio.CancelledError:
            # Expected during shutdown; don't fail lifespan teardown.
            pass
        except Exception:
            pass
        with _StartupTimer("application_registry_projection_epoch_seal"):
            await asyncio.to_thread(_seal_application_registry_projection_epoch, app)
        await shutdown()


# пересоздаём приложение с lifespan
@asynccontextmanager
async def lifespan(app: FastAPI):
    from adaos.services.incident_registry import (
        install_yjs_unraisablehook,
        uninstall_yjs_unraisablehook,
    )

    install_yjs_unraisablehook()
    lifecycle = RuntimeApplicationLifecycle(app, runtime_context_factory=_runtime_context)
    from adaos.services.bootstrap_reporting import deliver_pending_reports
    reporting_task = None
    try:
        async with _yjs_owner_gc_runtime(app):
            await lifecycle.start()
            reporting_task = asyncio.create_task(deliver_pending_reports(), name='bootstrap-report-delivery')
            try:
                yield
            finally:
                await lifecycle.stop()
    finally:
        # Also stop the independent reader if startup failed before the
        # runtime context entered its normal shutdown finalizer.
        sidecar_monitor = getattr(app.state, "sidecar_diag_monitor", None)
        if sidecar_monitor is not None:
            sidecar_monitor.stop()
            app.state.sidecar_diag_monitor = None
        if reporting_task:
            reporting_task.cancel()
            try:
                await reporting_task
            except asyncio.CancelledError:
                pass
        uninstall_yjs_unraisablehook()


_CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
_CORS_ALLOW_HEADERS = ["*"]


app = FastAPI(title="AdaOS API", lifespan=lifespan, version=BUILD_INFO.version)

# Materialization snapshots and bounded SDK projections are JSON-heavy. The
# browser advertises gzip support, so transferring their repeated schema keys
# uncompressed wastes startup latency and routed-hub bandwidth.
app.add_middleware(WorkerGZipMiddleware, minimum_size=1024, compresslevel=5)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # from local web app and routed browser shells
    allow_methods=_CORS_ALLOW_METHODS,
    allow_headers=_CORS_ALLOW_HEADERS,
    allow_credentials=False,  # токен идёт в заголовке, куки не нужны
)


@app.middleware("http")
async def private_network_access_middleware(request: Request, call_next):
    from adaos.apps.api.attachment_playback import playback_cors

    origin = str(request.headers.get("origin") or "").strip()
    requested_method = str(request.headers.get("access-control-request-method") or "").strip().upper()
    requested_headers = str(request.headers.get("access-control-request-headers") or "").strip()
    requested_private_network = str(request.headers.get("access-control-request-private-network") or "").strip().lower()
    credentialed_playback = bool(origin) and playback_cors(request)
    if (
        origin
        and request.method.upper() == "OPTIONS"
        and requested_method
        and (requested_private_network == "true" or credentialed_playback)
    ):
        response = Response(status_code=204)
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = requested_method
        response.headers["Access-Control-Allow-Private-Network"] = "true"
        if requested_headers:
            response.headers["Access-Control-Allow-Headers"] = requested_headers
        if credentialed_playback:
            response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
        return response

    response = await call_next(request)
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Private-Network"] = "true"
        response.headers["Vary"] = "Origin"
    if credentialed_playback:
        response.headers["Access-Control-Allow-Credentials"] = "true"
    return response


# The provider check is valid for at most a second. Observe it outside all
# response buffering and leave the normal private-network/CORS policy intact.
app.add_middleware(NotificationRelayEgress)


@app.get("/api/ping")
async def ping(request: Request = None, realtime_ingress: bool = False):
    # Discovery must bind an alternate local port to the same node before a
    # browser sends it credentials. Publish identifiers, never credentials or
    # arbitrary Root URLs; the browser resolves the zone via its directory.
    discovery_identity: dict[str, Any] = {}
    discovery_role = None
    try:
        conf = get_ctx().config
        discovery_role = getattr(conf, "role", None)
        discovery_identity = {
            "node_id": str(getattr(conf, "node_id", "") or "").strip() or None,
            "subnet_id": str(getattr(conf, "subnet_id", "") or "").strip() or None,
            "root_zone_id": str(getattr(conf, "zone_id", "") or "").strip().lower() or None,
        }
    except Exception:
        pass
    runtime = _runtime_identity_public_payload()
    result = {
        "ok": True,
        **discovery_identity,
        "ts": time.time(),
        "service": "adaos-runtime",
        "runtime": runtime,
        "readiness": _runtime_boot_readiness_payload(),
        "workload_admission": {
            "promoted_service_start": _promoted_service_start_status_payload(),
            "managed_nlu_install": _managed_nlu_install_status_payload(),
        },
    }
    if realtime_ingress:
        from adaos.services.realtime_ingress import discover_local_realtime_ingress

        ingress = await discover_local_realtime_ingress(request=request, identity={**discovery_identity, "role": discovery_role}, runtime=runtime)
        if ingress is not None:
            result["realtime_ingress"] = ingress
    return result


class SayRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    voice: str | None = Field(default=None, description="Опционально: имя/идентификатор голоса")


class TtsSynthesizeRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    voice: str | None = Field(default=None, max_length=128)
    lang: str | None = Field(default=None, max_length=32)
    voice_gender: str | None = Field(default=None, max_length=32)


class SayResponse(BaseModel):
    ok: bool
    duration_ms: int


def _make_tts(voice: str | None = None, lang: str | None = None):
    mode = get_tts_backend()
    if mode == "rhasspy":
        return RhasspyTTSAdapter(voice=voice, lang=lang)
    lang_hint = (lang or "").split("-", 1)[0] or None
    return NativeTTS(voice=voice, lang_hint=lang_hint)


def _synthesize_tts_audio(payload: TtsSynthesizeRequest) -> bytes:
    tts = _make_tts(voice=payload.voice, lang=payload.lang)
    synthesize = getattr(tts, "synthesize", None)
    if not callable(synthesize):
        raise RuntimeError("tts_synthesize_unavailable")
    data = synthesize(payload.text)
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise RuntimeError("tts_synthesize_empty")
    return bytes(data)


class SetAliasRequest(BaseModel):
    alias: str = Field(..., min_length=1, max_length=64)
    hub_id: str | None = Field(default=None, description="Optional hub/subnet id; ignored on hub, for logging only.")
    webspace_id: str | None = Field(default=None, max_length=128)


def _subnet_identity_payload() -> dict[str, Any]:
    conf = get_ctx().config
    subnet_id = str(getattr(conf, "subnet_id", "") or "").strip()
    primary_name = str(load_subnet_alias(subnet_id=subnet_id) or "").strip()
    names = [primary_name] if primary_name else []
    return {
        "schema": "adaos.subnet.identity.v1",
        "subnet_id": subnet_id,
        "subnet_names": names,
        "primary_subnet_name": primary_name,
        # Compatibility with the existing alias mutation response. New clients
        # must use the explicitly subnet-scoped fields above.
        "alias": primary_name or None,
    }


class ShutdownRequest(BaseModel):
    reason: str = Field(default="cli.stop", min_length=1, max_length=128)
    drain_timeout_sec: float = Field(default=_DEFAULT_SHUTDOWN_DRAIN_SEC, ge=0.0, le=30.0)
    signal_delay_sec: float = Field(default=_DEFAULT_SHUTDOWN_SIGNAL_DELAY_SEC, ge=0.0, le=5.0)
    lifecycle_scope: Literal["subnet", "runtime_retire"] = "subnet"
    shutdown_request_id: str | None = Field(default=None, max_length=180)
    expected_runtime_instance_id: str | None = Field(default=None, min_length=1, max_length=180)


class ShutdownResponse(BaseModel):
    ok: bool
    accepted: bool
    reason: str
    drain_timeout_sec: float
    shutdown_request_id: str | None = None


class DrainRequest(BaseModel):
    reason: str = Field(default="admin.drain", min_length=1, max_length=128)
    drain_timeout_sec: float = Field(default=_DEFAULT_SHUTDOWN_DRAIN_SEC, ge=0.0, le=30.0)


class DrainResponse(BaseModel):
    ok: bool
    accepted: bool
    node_state: str
    reason: str
    drain_timeout_sec: float
    quiescent: bool
    active_work: list[dict[str, Any]]


class AdminRootMcpCallRequest(BaseModel):
    tool_id: str = Field(..., min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None
    trace_id: str | None = None
    dry_run: bool = True
    scope: dict[str, Any] = Field(default_factory=dict)
    capability_profile: str | None = Field(default=None, max_length=80)
    actor: str | None = Field(default=None, max_length=200)


class CoreUpdateStartRequest(BaseModel):
    source_policy: dict[str, Any] | None = None
    target_rev: str = Field(default="", max_length=128)
    target_version: str = Field(default="", max_length=128)
    reason: str = Field(default="core.update", min_length=1, max_length=128)
    countdown_sec: float = Field(default=_DEFAULT_UPDATE_COUNTDOWN_SEC, ge=0.0, le=3600.0)
    drain_timeout_sec: float = Field(default=_DEFAULT_SHUTDOWN_DRAIN_SEC, ge=0.0, le=30.0)
    signal_delay_sec: float = Field(default=_DEFAULT_SHUTDOWN_SIGNAL_DELAY_SEC, ge=0.0, le=5.0)


class CoreUpdateCancelRequest(BaseModel):
    reason: str = Field(default="user.cancelled", min_length=1, max_length=128)


class CoreUpdateRollbackRequest(BaseModel):
    reason: str = Field(default="core.rollback", min_length=1, max_length=128)
    countdown_sec: float = Field(default=0.0, ge=0.0, le=3600.0)
    drain_timeout_sec: float = Field(default=_DEFAULT_SHUTDOWN_DRAIN_SEC, ge=0.0, le=30.0)
    signal_delay_sec: float = Field(default=_DEFAULT_SHUTDOWN_SIGNAL_DELAY_SEC, ge=0.0, le=5.0)


class CoreUpdateReconcileRequest(BaseModel):
    reason: str = Field(default="core.reconcile", min_length=1, max_length=128)
    countdown_sec: float = Field(default=60.0, ge=0.0, le=3600.0)
    manual: bool = Field(default=False, strict=True)


class RuntimePromoteActiveRequest(BaseModel):
    reason: str = Field(default="supervisor.fast_cutover", min_length=1, max_length=128)
    reconnect_hub_root: bool = Field(default=True)


def _core_update_blocks_promoted_service_start(status: dict[str, Any] | None) -> bool:
    payload = status if isinstance(status, dict) else {}
    state = str(payload.get("state") or "").strip().lower()
    phase = str(payload.get("phase") or "").strip().lower()
    if state in {"preparing", "prepared", "countdown", "draining", "stopping", "restarting", "applying", "validated"}:
        return True
    return state == "succeeded" and phase == "root_promoted"


def _promoted_service_start_wait_timeout_s() -> float:
    try:
        return max(
            30.0,
            min(900.0, float(os.getenv("ADAOS_PROMOTED_SERVICE_START_WAIT_TIMEOUT_SEC", "300") or "300")),
        )
    except Exception:
        return 300.0


async def _wait_for_promoted_service_start_admission(reason: str) -> dict[str, Any]:
    started_at = time.time()
    timeout_s = _promoted_service_start_wait_timeout_s()
    waiting_logged = False
    while True:
        status = await _read_core_update_status_async()
        state = str(status.get("state") or "").strip().lower() or None
        phase = str(status.get("phase") or "").strip().lower() or None
        elapsed_s = max(0.0, time.time() - started_at)
        if not _core_update_blocks_promoted_service_start(status):
            payload = {
                "state": "admitted",
                "reason": str(reason or "supervisor.fast_cutover"),
                "update_state": state,
                "update_phase": phase,
                "wait_elapsed_s": round(elapsed_s, 3),
                "updated_at": time.time(),
            }
            app.state.promoted_service_start_status = payload
            return payload
        if elapsed_s >= timeout_s:
            payload = {
                "state": "admission_timeout",
                "reason": str(reason or "supervisor.fast_cutover"),
                "update_state": state,
                "update_phase": phase,
                "wait_elapsed_s": round(elapsed_s, 3),
                "updated_at": time.time(),
            }
            app.state.promoted_service_start_status = payload
            logging.getLogger("adaos.runtime").warning(
                "promoted service skill start admission timed out reason=%s update_state=%s update_phase=%s "
                "elapsed_s=%.3f",
                reason,
                state,
                phase,
                elapsed_s,
            )
            return payload
        app.state.promoted_service_start_status = {
            "state": "waiting_core_update",
            "reason": str(reason or "supervisor.fast_cutover"),
            "update_state": state,
            "update_phase": phase,
            "wait_elapsed_s": round(elapsed_s, 3),
            "updated_at": time.time(),
        }
        if not waiting_logged:
            waiting_logged = True
            logging.getLogger("adaos.runtime").info(
                "deferring promoted service skill start until core update completes reason=%s "
                "update_state=%s update_phase=%s",
                reason,
                state,
                phase,
            )
        await asyncio.sleep(1.0)


async def _start_service_skills_after_promotion(reason: str) -> None:
    delivery_worker = getattr(app.state, "conversation_delivery_worker", None)
    if delivery_worker is not None:
        await asyncio.to_thread(delivery_worker.start)
    materialization_task = asyncio.create_task(
        _commit_startup_materializations_after_promotion(reason),
        name="runtime-promote-materialization-commit",
    )
    app.state.promoted_materialization_commit_task = materialization_task
    router_service = getattr(app.state, "router_service", None)
    activate_router = getattr(router_service, "activate_after_promotion", None)
    if callable(activate_router):
        try:
            await activate_router()
        except Exception:
            logging.getLogger("adaos.runtime").warning(
                "failed to activate router persistence after candidate promotion reason=%s",
                reason,
                exc_info=True,
            )
    admission = await _wait_for_promoted_service_start_admission(reason)
    from adaos.services.node_maintenance import from_context as maintenance_from_context
    from adaos.services.node_maintenance.worker import ensure_worker
    ensure_worker(maintenance_from_context())
    service_start_started_at = time.time()
    app.state.promoted_service_start_status = {
        **admission,
        "state": "starting",
        "updated_at": service_start_started_at,
    }
    try:
        await get_service_supervisor().start_all()
    except Exception as exc:
        app.state.promoted_service_start_status = {
            **admission,
            "state": "failed",
            "service_start_elapsed_s": round(max(0.0, time.time() - service_start_started_at), 3),
            "error_type": type(exc).__name__,
            "updated_at": time.time(),
        }
        logging.getLogger("adaos.runtime").warning(
            "failed to start service skills after candidate promotion reason=%s",
            reason,
            exc_info=True,
        )
    else:
        app.state.promoted_service_start_status = {
            **admission,
            "state": "ready",
            "service_start_elapsed_s": round(max(0.0, time.time() - service_start_started_at), 3),
            "updated_at": time.time(),
        }
    try:
        await asyncio.shield(materialization_task)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.getLogger("adaos.runtime").warning(
            "promoted startup materialization commit task failed reason=%s",
            reason,
            exc_info=True,
        )
    try:
        delay_s = max(
            0.0,
            float(os.getenv("ADAOS_RUNTIME_PROMOTION_READY_EVENT_DELAY_S", "2") or "2"),
        )
    except Exception:
        delay_s = 2.0
    if delay_s > 0.0:
        await asyncio.sleep(min(delay_s, 30.0))
    try:
        await sdk_data_bus.emit(
            "sys.ready",
            {
                "ts": time.time(),
                "promoted": True,
                "reason": str(reason or "supervisor.fast_cutover"),
            },
            source="lifecycle.promotion",
            actor="system",
        )
    except Exception:
        logging.getLogger("adaos.runtime").warning(
            "failed to emit deferred sys.ready after candidate promotion reason=%s",
            reason,
            exc_info=True,
        )


async def _refresh_candidate_yjs_checkpoints() -> dict[str, Any]:
    hydration = getattr(app.state, "webspace_materialization_hydration_task", None)
    if isinstance(hydration, asyncio.Task) and hydration is not asyncio.current_task():
        prewarm = getattr(app.state, "post_ready_catalog_materialization_prewarm", {})
        if not hydration.done() and isinstance(prewarm, dict) and prewarm.get("state") == "waiting":
            # A passive candidate cannot produce interactive first paint.
            # Quiesce this optional wait rather than putting its grace period
            # on the supervisor's bounded promotion request.
            hydration.cancel()
            await asyncio.gather(hydration, return_exceptions=True)
            app.state.webspace_materialization_hydration_task = None
        elif hydration.cancelled():
            app.state.webspace_materialization_hydration_task = None
        else:
            await asyncio.shield(hydration)
    from adaos.services.yjs.gateway import refresh_candidate_yjs_checkpoints

    result = await refresh_candidate_yjs_checkpoints()
    app.state.promoted_yjs_checkpoint_refresh = result
    return result


async def _commit_startup_materializations_after_promotion(reason: str) -> dict[str, Any]:
    status: dict[str, Any] = {
        "state": "waiting",
        "reason": str(reason or "supervisor.fast_cutover"),
        "started_at": time.time(),
        "updated_at": time.time(),
    }
    app.state.promoted_materialization_commit_status = status
    hydration_task = getattr(app.state, "webspace_materialization_hydration_task", None)
    try:
        if isinstance(hydration_task, asyncio.Task) and hydration_task is not asyncio.current_task():
            await asyncio.shield(hydration_task)
        if not runtime_shared_state_write_authorized():
            result = {
                "ok": True,
                "accepted": False,
                "reason": "shared_state_write_not_authorized",
            }
        else:
            from adaos.services.scenario.webspace_runtime import (
                commit_cached_startup_materializations_after_promotion,
            )

            result = await commit_cached_startup_materializations_after_promotion()
        status.update(
            {
                "state": "complete" if bool(result.get("ok")) else "degraded",
                "result": result,
                "completed_at": time.time(),
                "updated_at": time.time(),
            }
        )
        logging.getLogger("adaos.runtime").info(
            "promoted startup materialization commit finished reason=%s result=%s",
            reason,
            json.dumps(result, ensure_ascii=True, sort_keys=True),
        )
        return result
    except asyncio.CancelledError:
        status.update({"state": "cancelled", "updated_at": time.time()})
        raise
    except Exception as exc:
        status.update(
            {
                "state": "failed",
                "error_type": type(exc).__name__,
                "completed_at": time.time(),
                "updated_at": time.time(),
            }
        )
        logging.getLogger("adaos.runtime").warning(
            "failed to commit startup materializations after candidate promotion reason=%s",
            reason,
            exc_info=True,
        )
        return {
            "ok": False,
            "accepted": False,
            "reason": "commit_failed",
            "error_type": type(exc).__name__,
        }


def _schedule_promoted_runtime_service_start(reason: str) -> dict[str, Any]:
    app.state.promoted_service_start_status = {
        "state": "queued",
        "reason": str(reason or "supervisor.fast_cutover"),
        "update_state": None,
        "update_phase": None,
        "updated_at": time.time(),
    }
    try:
        task = asyncio.create_task(
            _start_service_skills_after_promotion(reason),
            name="runtime-promote-service-start",
        )
    except RuntimeError as exc:
        return {
            "background": False,
            "scheduled": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
    return {
        "background": True,
        "scheduled": True,
        "task": task.get_name(),
    }


@app.get("/api/subnet/alias")
async def get_alias(token=Depends(require_token)):
    return {"ok": True, **_subnet_identity_payload()}


async def _refresh_subnet_alias_dependents(event_payload: dict[str, Any], bus: Any) -> None:
    """Refresh derived views after the durable subnet identity is saved.

    Projection materialization and local event handlers are deliberately kept
    out of the Settings request path.  Either may wait on Yjs or perform slow
    synchronous I/O; neither is required to acknowledge the authoritative
    ``node.yaml`` mutation.
    """
    try:
        from adaos.services import named_entity_projection

        webspace_ids: list[str] = []
        requested_webspace_id = str(event_payload.get("webspace_id") or "").strip()
        if requested_webspace_id:
            webspace_ids.append(requested_webspace_id)
        default_webspace_id = named_entity_projection.default_webspace_id()
        if default_webspace_id not in webspace_ids:
            webspace_ids.append(default_webspace_id)
        for webspace_id in webspace_ids:
            await asyncio.wait_for(
                named_entity_projection.request_named_entity_projection(
                    webspace_id=webspace_id,
                    reason="subnet.alias.changed",
                    refresh=True,
                    wait=True,
                ),
                timeout=2.5,
            )
    except Exception as exc:
        _runtime_log.warning("subnet alias projection refresh failed error=%s", exc, exc_info=True)

    try:
        from adaos.domain import Event as _Ev

        event = _Ev(
            type="subnet.alias.changed",
            payload=event_payload,
            source="api",
            ts=time.time(),
        )
        await asyncio.to_thread(bus.publish, event)
    except Exception as exc:
        _runtime_log.warning("subnet alias event publication failed error=%s", exc, exc_info=True)


@app.post("/api/subnet/alias")
async def set_alias(body: SetAliasRequest, background: BackgroundTasks, token=Depends(require_token)):
    try:
        ctx = get_ctx()
        conf = ctx.config
        save_subnet_alias(body.alias, subnet_id=conf.subnet_id)
        event_payload = {
            "alias": body.alias,
            "subnet_id": conf.subnet_id,
            "webspace_id": body.webspace_id,
        }
        background.add_task(_refresh_subnet_alias_dependents, event_payload, ctx.bus)
        return {
            "ok": True,
            **_subnet_identity_payload(),
            "projection_refreshed": False,
            "projection_refresh_scheduled": True,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/admin/shutdown", response_model=ShutdownResponse, dependencies=[Depends(require_token)])
async def admin_shutdown(body: ShutdownRequest, background: BackgroundTasks):
    if (body.expected_runtime_instance_id is not None
            and body.expected_runtime_instance_id != runtime_identity_snapshot().get("runtime_instance_id")):
        raise HTTPException(status_code=409, detail="runtime_shutdown_instance_mismatch")
    conf = get_ctx().config
    request_drain(reason=body.reason)
    if getattr(app.state, "shutdown_requested", False):
        return ShutdownResponse(
            ok=True,
            accepted=False,
            reason=str(getattr(app.state, "shutdown_reason", body.reason)),
            drain_timeout_sec=float(getattr(app.state, "shutdown_drain_timeout", body.drain_timeout_sec)),
            shutdown_request_id=str(getattr(app.state, "shutdown_request_id", "") or "").strip() or None,
        )

    shutdown_request_id = str(body.shutdown_request_id or "").strip() or _new_shutdown_request_id("api.shutdown")
    app.state.shutdown_requested = True
    app.state.shutdown_reason = body.reason
    app.state.shutdown_drain_timeout = float(body.drain_timeout_sec)
    app.state.shutdown_lifecycle_scope = body.lifecycle_scope
    app.state.shutdown_request_id = shutdown_request_id
    profile_mode = str(os.getenv("ADAOS_SUPERVISOR_PROFILE_MODE") or "normal").strip().lower()
    shutdown_debug_payload: dict[str, Any] = {
        "entered_at": time.time(),
        "shutdown_request_id": shutdown_request_id,
        "reason": body.reason,
        "drain_timeout_sec": float(body.drain_timeout_sec),
        "signal_delay_sec": float(body.signal_delay_sec),
        "profile_mode": profile_mode,
        "session_id": str(os.getenv("ADAOS_SUPERVISOR_PROFILE_SESSION_ID") or "").strip() or None,
        "finish_result": None,
    }
    _runtime_log.info(
        "admin shutdown entered reason=%s profile_mode=%s session_id=%s drain_timeout_sec=%s signal_delay_sec=%s",
        body.reason,
        profile_mode,
        shutdown_debug_payload.get("session_id"),
        body.drain_timeout_sec,
        body.signal_delay_sec,
    )
    _write_runtime_profile_shutdown_debug(shutdown_debug_payload)
    if profile_mode != "normal":
        finish_result = finish_active_runtime_memory_profile()
        shutdown_debug_payload["finish_result"] = finish_result
        shutdown_debug_payload["finished_at"] = time.time()
        _write_runtime_profile_shutdown_debug(shutdown_debug_payload)
        _runtime_log.info(
            "admin shutdown finish result session_id=%s profile_mode=%s result=%s",
            shutdown_debug_payload.get("session_id"),
            profile_mode,
            finish_result,
        )
        if finish_result.get("ok"):
            _runtime_log.info(
                "runtime memory profile finalized during admin shutdown session_id=%s profile_mode=%s finished=%s",
                finish_result.get("session_id"),
                finish_result.get("profile_mode"),
                finish_result.get("finished"),
            )
        else:
            _runtime_log.warning(
                "runtime memory profile finalize during admin shutdown did not complete result=%s",
                finish_result,
            )
    if _shutdown_emits_subnet_lifecycle(app):
        stopping_payload = {
            "subnet_id": conf.subnet_id,
            "reason": body.reason,
        }
        await _emit_shutdown_event(
            "subnet.stopping",
            stopping_payload,
            drain_timeout=body.drain_timeout_sec,
        )
    else:
        _runtime_log.info(
            "runtime-scoped shutdown skips subnet lifecycle events reason=%s",
            body.reason,
        )
        await asyncio.to_thread(wait_for_runtime_work, body.drain_timeout_sec)
    app.state.shutdown_stopping_emitted = True
    background.add_task(_request_process_shutdown, body.signal_delay_sec)
    return ShutdownResponse(
        ok=True,
        accepted=True,
        reason=body.reason,
        drain_timeout_sec=body.drain_timeout_sec,
        shutdown_request_id=shutdown_request_id,
    )


@app.post("/api/admin/drain", response_model=DrainResponse, dependencies=[Depends(require_token)])
async def admin_drain(body: DrainRequest):
    conf = get_ctx().config
    was_draining = is_draining()
    lifecycle = request_drain(reason=body.reason)
    quiescent = await _emit_shutdown_event(
        "subnet.draining",
        {
            "subnet_id": conf.subnet_id,
            "reason": body.reason,
        },
        drain_timeout=body.drain_timeout_sec,
    )
    return DrainResponse(
        ok=True,
        accepted=not was_draining,
        node_state=lifecycle.node_state,
        reason=lifecycle.reason,
        drain_timeout_sec=body.drain_timeout_sec,
        quiescent=quiescent,
        active_work=runtime_lifecycle_snapshot()["active_work"],
    )


@app.get("/api/admin/lifecycle", dependencies=[Depends(require_token)])
async def admin_lifecycle():
    task = getattr(app.state, "artifact_delayed_verification_task", None)
    if task is None:
        observation_worker = {"status": "not_started"}
    elif task.cancelled():
        observation_worker = {"status": "cancelled"}
    elif not task.done():
        observation_worker = {
            "status": "running",
            "poll_seconds": _artifact_observation_poll_seconds(),
        }
    else:
        try:
            error = task.exception()
        except asyncio.CancelledError:
            error = None
        observation_worker = {
            "status": "failed" if error is not None else "completed",
            "error": f"{type(error).__name__}: {error}" if error is not None else None,
        }
    return {
        "ok": True,
        "lifecycle": runtime_lifecycle_snapshot(),
        "runtime": _runtime_identity_public_payload(),
        "artifact_delayed_verification": observation_worker,
        "application_registry_projection": {
            "epoch_id": getattr(app.state, "application_registry_projection_epoch_id", None),
            "startup": getattr(app.state, "application_registry_projection_startup", None),
            "previous_snapshot_trust": getattr(
                app.state,
                "application_registry_projection_previous_snapshot_trust",
                None,
            ),
            "seal_receipt": getattr(app.state, "application_registry_projection_seal_receipt", None),
            "seal_error": getattr(app.state, "application_registry_projection_seal_error", None),
            "shutdown_request_id": getattr(app.state, "shutdown_request_id", None),
        },
    }


@app.get("/api/admin/root_mcp/logs/{category}", dependencies=[Depends(require_token)])
async def admin_root_mcp_logs(
    category: str,
    limit: int = 5,
    lines: int = 200,
    contains: str | None = None,
    query: str | None = None,
    cursor: str | None = None,
    page_size: int = 50,
    skill: str | None = None,
    file: str | None = None,
    scope: str | None = None,
    include_hub: bool = True,
):
    try:
        category_token = normalize_log_category(category)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown log category: {category}") from exc

    conf = get_ctx().config
    requested_scope = str(scope or "").strip().lower() or "root_local"
    if requested_scope == "subnet_active":
        subnet_id = str(getattr(conf, "subnet_id", None) or "").strip()
        if not subnet_id:
            raise HTTPException(status_code=400, detail="subnet_active logs require configured subnet_id")
        logs = await aggregate_subnet_logs(
            category=category_token,
            subnet_id=subnet_id,
            limit=limit,
            lines=lines,
            contains=contains,
            query=query,
            cursor=cursor,
            page_size=page_size,
            skill=skill,
            file=file,
            include_hub=include_hub,
        )
        return {"ok": True, "logs": logs}

    return {
        "ok": True,
        "logs": list_local_logs(
            category=category_token,
            limit=limit,
            lines=lines,
            contains=contains,
            query=query,
            cursor=cursor,
            page_size=page_size,
            skill=skill,
            file=file,
            source_mode="node_local_logs_dir",
        ),
    }


class _UsersAccessRead:
    def __init__(self, slot: asyncio.Lock, arguments: dict[str, Any]) -> None:
        self.waiters = 0
        self.admitted = False
        self.task = asyncio.create_task(self._invoke(slot, arguments))

    async def _invoke(self, slot: asyncio.Lock, arguments: dict[str, Any]) -> RootMcpResponseEnvelope:
        from adaos.services.runtime_executor import run_runtime_interactive

        queued_at = time.perf_counter()
        async with slot:
            self.admitted = True
            wait_ms = (time.perf_counter() - queued_at) * 1000
            if wait_ms >= 250:
                _runtime_log.warning(
                    "local Root MCP admission wait tool=users_access.summary request_id=%s wait_ms=%.3f",
                    arguments["request_id"],
                    wait_ms,
                )
            return await run_runtime_interactive(invoke_root_mcp_tool, "users_access.summary", **arguments)


class _UsersAccessReads:
    """Admit one summary at a time before any work reaches the shared pool."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.slot = asyncio.Lock()
        self.pending: dict[object, _UsersAccessRead] = {}

    def _forget(self, key: object, read: _UsersAccessRead) -> None:
        if self.pending.get(key) is read:
            del self.pending[key]
        if not read.task.cancelled():
            read.task.exception()

    async def run(self, arguments: dict[str, Any]) -> RootMcpResponseEnvelope:
        # Match the entire authorized call so a retry cannot cross actors or scopes.
        key = json.dumps(arguments, sort_keys=True) if arguments["request_id"] else object()
        read = self.pending.get(key)
        if read is None:
            read = _UsersAccessRead(self.slot, arguments)
            self.pending[key] = read
            read.task.add_done_callback(lambda _: self._forget(key, read))
        read.waiters += 1
        try:
            # Once admitted, the thread keeps running after a caller disconnects.
            return await asyncio.shield(read.task)
        finally:
            read.waiters -= 1
            if read.waiters == 0 and not read.admitted and not read.task.done():
                del self.pending[key]
                read.task.cancel()


@app.post("/api/admin/root_mcp/call", dependencies=[Depends(require_token)])
async def admin_root_mcp_call(body: AdminRootMcpCallRequest, http_response: Response = None):
    from adaos.services.companion.plane import TOOLS as companion_lab_tools
    from adaos.services.applications.node_availability import NODE_AVAILABILITY_CAPABILITY, NODE_AVAILABILITY_TOOL
    from adaos.services.applications.registry_read import DEVELOPMENT_CBS_CAPABILITY, DEVELOPMENT_CBS_TOOL
    from adaos.services.root_mcp.applications_plane import local_lifecycle_tool_capabilities
    from adaos.services.root_mcp.public_sites_plane import local_tool_capabilities as public_site_tool_capabilities
    from adaos.services.root_mcp.site_studio_entitlements_plane import local_tool_capabilities as site_studio_entitlement_tool_capabilities

    allowed_tools = {
        **local_lifecycle_tool_capabilities(),
        **public_site_tool_capabilities(),
        **site_studio_entitlement_tool_capabilities(),
        **{name: contract[2] for name, contract in companion_lab_tools.items()},
        "companion.context.get": "companion.read",
        "companion.action.preview": "companion.execute",
        "companion.action.execute": "companion.execute",
        "companion.activity.list": "companion.read",
        "companion.capability_request.capture": "companion.request",
        "development.get_descriptor_item": "development.read.descriptors",
        "development.search_descriptors": "development.read.descriptors",
        "dev_ticket.list": "development.read.tickets",
        "dev_ticket.show": "development.read.tickets",
        "dev_ticket.events": "development.read.tickets",
        "dev_ticket.create": "development.write.tickets",
        "dev_ticket.operate": "development.write.tickets",
        "desktop.preview_action": "development.read.descriptors",
        "nlu_authoring.check_phrase": "development.read.descriptors",
        "applications.list": "applications.read",
        "applications.changes": "applications.read",
        "subnet.nodes.list": "subnet.nodes.read",
        "subnet.nodes.show": "subnet.nodes.read",
        "subnet.nodes.changes": "subnet.nodes.read",
        "applications.list_components": "applications.read",
        "applications.list_placements": "applications.read",
        "applications.assess_updates": "applications.read",
        "applications.plan_updates": "applications.plan",
        "applications.get_update_batch": "applications.read",
        "applications.apply_updates": "applications.apply",
        "applications.list_home_targets": "applications.read",
        "applications.set_home_pin": "applications.apply",
        "applications.set_home_pins": "applications.apply",
        "applications.reorder_home": "applications.apply",
        "applications.update_settings": "applications.apply",
        "applications.show": "applications.read",
        "applications.observe_federated_release": "applications.read",
        NODE_AVAILABILITY_TOOL: NODE_AVAILABILITY_CAPABILITY,
        "applications.observe_cbs": "applications.read",
        "applications.observe_tool_interface": "applications.read",
        "applications.list_cbs_requirements": "applications.read",
        "applications.list_cbs_requirement_contracts": "applications.read",
        DEVELOPMENT_CBS_TOOL: DEVELOPMENT_CBS_CAPABILITY,
        "applications.list_package_impact": "applications.read",
        "applications.list_cbs_dependency_impact": "applications.read",
        "applications.access.show": "applications.read",
        "applications.access.users": "applications.read",
        "applications.access.reviews": "applications.read",
        "applications.access.privacy": "applications.read",
        "applications.access.simulate": "applications.read",
        "applications.access.grant": "applications.apply",
        "applications.access.change": "applications.apply",
        "applications.access.revoke": "applications.apply",
        "applications.access.export": "applications.read",
        "applications.access.import": "applications.apply",
        "applications.access.connected_account": "applications.apply",
        "applications.access.update_review": "applications.read",
        "applications.access.profile": "applications.read",
        "applications.access.verify_release": "applications.plan",
        "applications.list_releases": "applications.read",
        "applications.list_operations": "applications.read",
        "applications.get_operation": "applications.read",
        "applications.setup.show": "applications.read",
        "applications.setup.configure": "applications.apply",
        "applications.setup.credential": "applications.apply",
        "applications.setup.provider": "applications.apply",
        "applications.list_development_reports": "applications.report",
        "applications.list_development_report_intakes": "applications.publisher.read",
        "applications.review_development_reports": "applications.publisher.triage",
        "applications.development.work_plan": "applications.develop",
        "applications.development.conversation_context": "applications.develop",
        "applications.development.list_planning_applications": "applications.develop",
        "applications.development.compare_editions": "applications.develop",
        "applications.development.get_edition_facts": "applications.develop",
        "applications.development.plan_source_alignment": "applications.develop",
        "applications.development.apply_source_alignment": "applications.develop",
        "applications.development.read_edition_source": "applications.develop",
        "applications.development.change_work_plan": "applications.develop",
        "applications.development.list_operations": "applications.develop",
        "applications.development.get_operation": "applications.develop",
        "applications.development.reconcile_operation": "applications.recover",
        "applications.development.delete": "applications.develop",
        "applications.development.materialize": "applications.develop",
        "applications.development.preview": "applications.develop",
        "applications.development.create_trial": "applications.develop",
        "applications.development.decide_trial": "applications.develop",
        "applications.development.publish_link_trial": "applications.publish",
        "applications.development.publish_prerelease": "applications.publish",
        "applications.development.promote_stable": "applications.publish",
        "applications.development.publish_to_registry": "applications.publish",
        "applications.development.publish_stable_source": "applications.publish",
        "applications.plan": "applications.plan",
        "applications.apply": "applications.apply",
        "users_access.summary": "users_access.read",
        "users_access.scope_options": "users_access.read",
        "users_access.current_profile": "profile.read.self",
        "users_access.builder_conversation_defaults": "profile.read.self",
        "users_access.set_builder_conversation_default": "profile.write.self",
        "users_access.update_current_profile": "profile.write.self",
        "users_access.grant_role": "users_access.manage",
        "users_access.create_invite": "users_access.invite",
        "users_access.create_device_pairing": "users_access.manage",
        "users_access.create_admin_recovery": "users_access.manage",
        "users_access.revoke_invite": "users_access.manage",
        "users_access.revoke_device": "users_access.manage",
        "users_access.revoke_session": "users_access.manage",
    }
    tool_id = str(body.tool_id or "").strip()
    if tool_id not in allowed_tools:
        raise HTTPException(status_code=403, detail={"code": "tool_not_allowed", "tool_id": tool_id})
    required_capability = allowed_tools[tool_id]

    conf = get_ctx().config
    scope = dict(body.scope or {})
    scope.setdefault("subnet_id", str(getattr(conf, "subnet_id", "") or "").strip() or None)
    scope.setdefault("target_id", f"hub:{scope.get('subnet_id')}" if scope.get("subnet_id") else None)
    # `require_token` authenticates the shared node credential as the local
    # owner. Keep that subject identity through the Root MCP bridge so the
    # access plane can apply and audit its owner policy.
    requested_actor = str(body.actor or "").strip()
    if requested_actor and not requested_actor.startswith("skill:"):
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_local_actor", "actor": requested_actor},
        )
    actor = requested_actor or f"user:{current_user_id(get_ctx())}"
    capabilities = [required_capability]
    grant_source = "local_owner_tool_allowlist"
    profile = str(body.capability_profile or "").strip()
    if profile:
        from adaos.services.root_mcp.sessions import DEFAULT_CAPABILITY_PROFILES

        profile_capabilities = DEFAULT_CAPABILITY_PROFILES.get(profile)
        if profile_capabilities is None or required_capability not in profile_capabilities:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "capability_profile_forbidden",
                    "capability_profile": profile,
                    "required_capability": required_capability,
                },
            )
        capabilities = list(profile_capabilities)
        grant_source = "local_capability_profile"
    from adaos.services.runtime_executor import run_runtime_interactive

    call_arguments = dict(
        arguments=dict(body.arguments or {}),
        request_id=body.request_id,
        trace_id=body.trace_id,
        actor=actor,
        auth_method="root_token",
        dry_run=body.dry_run,
        scope=scope,
        auth_context={
            "method": "root_token",
            "actor": actor,
            # This context is assembled only after require_token authenticated
            # the local Core control request. RegistryReadPort uses the marker
            # to distinguish this trusted bridge from a caller-asserted actor.
            "local_control_authenticated": True,
            "capabilities": capabilities,
            "capability_profile": profile or None,
            "grant_source": grant_source,
            "allowed_target_ids": [scope.get("target_id")] if scope.get("target_id") else [],
            "subnet_id": scope.get("subnet_id"),
        },
    )
    if tool_id == "users_access.summary":
        reads = getattr(app.state, "users_access_reads", None)
        if reads is None or reads.loop is not asyncio.get_running_loop():
            reads = app.state.users_access_reads = _UsersAccessReads()
        response = await reads.run(call_arguments)
    else:
        response = await run_runtime_interactive(invoke_root_mcp_tool, tool_id, **call_arguments)
    if tool_id in {"applications.release_links.issue", NODE_AVAILABILITY_TOOL, DEVELOPMENT_CBS_TOOL} and http_response is not None:
        http_response.headers["Cache-Control"] = "no-store"
    return {"ok": response.ok, "scope": scope, "response": response.to_dict()}


@app.post("/api/admin/update/start", dependencies=[Depends(require_token)])
async def admin_update_start(body: CoreUpdateStartRequest):
    _ensure_runtime_admin_mutation_allowed("update.start")
    disabled_reason = core_update_reactions_disabled_reason()
    if disabled_reason:
        status = await _read_core_update_status_async()
        return {
            "ok": True,
            "accepted": False,
            "skipped": True,
            "reason": disabled_reason,
            "status": status,
        }
    from adaos.services.core_update_admission import bind_transition_source
    from adaos.services.source_policy import SourcePolicyError
    request = {"action": "update", "target_rev": body.target_rev, "target_version": body.target_version,
               "source_policy": body.source_policy}
    try:
        await asyncio.to_thread(bind_transition_source, request)
    except SourcePolicyError as exc:
        raise HTTPException(status_code=409, detail={"code": str(exc)}) from exc
    body.source_policy = request.get("source_policy")
    supervisor_payload = await asyncio.to_thread(_try_forward_update_start_to_supervisor, body)
    if supervisor_payload is not None:
        return supervisor_payload
    _ensure_runtime_update_restart_authority("update.start")
    existing = getattr(app.state, "core_update_task", None)
    if existing is not None and not existing.done():
        return {"ok": True, "accepted": False, "status": await _read_core_update_status_async()}
    if getattr(app.state, "shutdown_requested", False):
        return {"ok": True, "accepted": False, "status": await _read_core_update_status_async()}

    await asyncio.to_thread(clear_core_update_plan)
    status = await write_core_update_status_async(
        {
            "state": "countdown",
            "phase": "countdown",
            "action": "update",
            "target_rev": str(body.target_rev or ""),
            "target_version": str(body.target_version or ""),
            "source_policy": body.source_policy,
            "reason": body.reason,
            "countdown_sec": float(body.countdown_sec),
            "drain_timeout_sec": float(body.drain_timeout_sec),
            "signal_delay_sec": float(body.signal_delay_sec),
            "started_at": time.time(),
            "scheduled_for": time.time() + float(body.countdown_sec),
        }
    )
    task = asyncio.create_task(
        _core_update_countdown_worker(
            app,
            action="update",
            target_rev=str(body.target_rev or ""),
            target_version=str(body.target_version or ""),
            reason=body.reason,
            countdown_sec=float(body.countdown_sec),
            drain_timeout_sec=float(body.drain_timeout_sec),
            signal_delay_sec=float(body.signal_delay_sec),
            source_policy_snapshot=body.source_policy,
        ),
        name="core-update-countdown",
    )
    app.state.core_update_task = task
    return {"ok": True, "accepted": True, "status": status}


@app.post("/api/admin/update/cancel", dependencies=[Depends(require_token)])
async def admin_update_cancel(body: CoreUpdateCancelRequest):
    _ensure_runtime_admin_mutation_allowed("update.cancel")
    supervisor_payload = await asyncio.to_thread(_try_forward_update_cancel_to_supervisor, body)
    if supervisor_payload is not None:
        return supervisor_payload
    task = getattr(app.state, "core_update_task", None)
    await asyncio.to_thread(clear_core_update_plan)
    if task is None or task.done():
        status = await write_core_update_status_async(
            {
                "state": "cancelled",
                "phase": "countdown",
                "message": "no pending countdown task",
                "reason": body.reason,
            }
        )
        return {"ok": True, "accepted": False, "status": status}

    task.cancel()
    app.state.core_update_task = None
    current_status = await _read_core_update_status_async()
    status = await write_core_update_status_async(
        {
            "state": "cancelled",
            "phase": "countdown",
            "action": str(current_status.get("action") or "update"),
            "message": "core update cancelled by request",
            "reason": body.reason,
            "drain_timeout_sec": float(current_status.get("drain_timeout_sec") or _DEFAULT_SHUTDOWN_DRAIN_SEC),
            "signal_delay_sec": float(current_status.get("signal_delay_sec") or _DEFAULT_SHUTDOWN_SIGNAL_DELAY_SEC),
        }
    )
    return {"ok": True, "accepted": True, "status": status}


@app.post("/api/admin/update/rollback", dependencies=[Depends(require_token)])
async def admin_update_rollback(body: CoreUpdateRollbackRequest):
    _ensure_runtime_admin_mutation_allowed("update.rollback")
    disabled_reason = core_update_reactions_disabled_reason()
    if disabled_reason:
        status = await _read_core_update_status_async()
        return {
            "ok": True,
            "accepted": False,
            "skipped": True,
            "reason": disabled_reason,
            "status": status,
        }
    supervisor_payload = await asyncio.to_thread(_try_forward_update_rollback_to_supervisor, body)
    if supervisor_payload is not None:
        return supervisor_payload
    _ensure_runtime_update_restart_authority("update.rollback")
    existing = getattr(app.state, "core_update_task", None)
    if existing is not None and not existing.done():
        return {"ok": True, "accepted": False, "status": await _read_core_update_status_async()}
    if getattr(app.state, "shutdown_requested", False):
        return {"ok": True, "accepted": False, "status": await _read_core_update_status_async()}

    await asyncio.to_thread(clear_core_update_plan)
    status = await write_core_update_status_async(
        {
            "state": "countdown",
            "phase": "countdown",
            "action": "rollback",
            "reason": body.reason,
            "countdown_sec": float(body.countdown_sec),
            "drain_timeout_sec": float(body.drain_timeout_sec),
            "signal_delay_sec": float(body.signal_delay_sec),
            "started_at": time.time(),
            "scheduled_for": time.time() + float(body.countdown_sec),
        }
    )
    task = asyncio.create_task(
        _core_update_countdown_worker(
            app,
            action="rollback",
            target_rev="",
            target_version="",
            reason=body.reason,
            countdown_sec=float(body.countdown_sec),
            drain_timeout_sec=float(body.drain_timeout_sec),
            signal_delay_sec=float(body.signal_delay_sec),
        ),
        name="core-update-rollback-countdown",
    )
    app.state.core_update_task = task
    return {"ok": True, "accepted": True, "status": status}


@app.post("/api/admin/update/reconcile", dependencies=[Depends(require_token)])
async def admin_update_reconcile(body: CoreUpdateReconcileRequest):
    _ensure_runtime_admin_mutation_allowed("update.reconcile")
    disabled_reason = core_update_reactions_disabled_reason()
    if disabled_reason:
        status = await _read_core_update_status_async()
        return {
            "ok": True,
            "accepted": False,
            "skipped": True,
            "reason": disabled_reason,
            "status": status,
        }
    existing = getattr(app.state, "core_update_task", None)
    if existing is not None and not existing.done():
        status = await _read_core_update_status_async()
        return {
            "ok": True,
            "accepted": False,
            "skipped": True,
            "reason": "update_task_in_progress",
            "status": status,
        }
    if getattr(app.state, "shutdown_requested", False):
        status = await _read_core_update_status_async()
        return {
            "ok": True,
            "accepted": False,
            "skipped": True,
            "reason": "runtime_shutdown_requested",
            "status": status,
        }
    try:
        from adaos.services.root.core_update_sync import reconcile_hub_core_update

        result = await asyncio.to_thread(
            reconcile_hub_core_update,
            get_ctx().config,
            countdown_sec=float(body.countdown_sec),
            manual=body.manual,
        )
    except Exception as exc:
        status = await _read_core_update_status_async()
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "core_update_reconcile_failed",
                "error_type": type(exc).__name__,
                "message": str(exc)[:500],
                "reason": body.reason,
                "status": status,
            },
        )
    payload = result if isinstance(result, dict) else {"ok": bool(result)}
    status = await _read_core_update_status_async()
    return {
        "ok": True,
        "accepted": bool(payload.get("needs_update") or payload.get("dispatch")),
        "reason": body.reason,
        "result": payload,
        "status": status,
    }


@app.post("/api/admin/runtime/promote-active", dependencies=[Depends(require_token)])
async def admin_runtime_promote_active(body: RuntimePromoteActiveRequest):
    promotion_lock = getattr(app.state, "runtime_promotion_lock", None)
    if promotion_lock is None:
        promotion_lock = asyncio.Lock()
        app.state.runtime_promotion_lock = promotion_lock
    async with promotion_lock:
        return await _promote_runtime_to_active(body)


async def _promote_runtime_to_active(body: RuntimePromoteActiveRequest):
    info = _runtime_identity_public_payload()
    current_role = str(info.get("transition_role") or "active").strip().lower() or "active"
    if current_role == "active":
        if not runtime_shared_state_write_authorized():
            raise HTTPException(status_code=503, detail={"ok": False, "error": "runtime_authority_promotion_pending"})
        return {
            "ok": True,
            "accepted": False,
            "message": "runtime already active",
            "reason": body.reason,
            "runtime": _runtime_identity_public_payload(),
            "reconnect": None,
        }

    from adaos.adapters.db.access_link_store import require_indexed_access_controller

    try:
        require_indexed_access_controller()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=503,
            detail={"ok": False, "error": "access_link_store_requires_qualified_supervisor"},
        ) from exc

    boot_readiness = _runtime_boot_readiness_payload()
    if not bool(boot_readiness.get("ready")):
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "runtime_boot_not_ready",
                "readiness": boot_readiness,
            },
        )

    handoff_unit: dict[str, Any] | None = None
    try:
        from adaos.services.autostart import ensure_linux_process_handoff_unit

        handoff_unit = ensure_linux_process_handoff_unit()
    except Exception as exc:
        handoff_unit = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
    if (
        sys.platform.startswith("linux")
        and _truthy_value(os.getenv("ADAOS_AUTOSTART_MANAGED"))
        and not bool((handoff_unit or {}).get("ok"))
    ):
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "supervisor_handoff_unit_unavailable",
                "handoff_unit": handoff_unit,
            },
        )
    # The old active runtime has stopped and flushed its final checkpoints.
    # Refresh passive prewarm caches before advertising active authority or
    # admitting browser traffic; HTTP readiness alone does not prove Yjs is current.
    try:
        yjs_checkpoint_refresh = await _refresh_candidate_yjs_checkpoints()
    except Exception as exc:
        _runtime_log.warning("candidate Yjs checkpoint refresh failed (%s)", type(exc).__name__, exc_info=True)
        raise HTTPException(
            status_code=503,
            detail={"ok": False, "error": "candidate_yjs_checkpoint_refresh_failed", "error_type": type(exc).__name__},
        ) from exc

    previous_transition_role = str(os.getenv("ADAOS_RUNTIME_TRANSITION_ROLE") or "candidate").strip() or "candidate"
    previous_shared_state_authority = os.environ.get("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED")
    os.environ["ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED"] = "0"
    os.environ["ADAOS_RUNTIME_TRANSITION_ROLE"] = "active"
    reconnect_result: dict[str, Any] | None = None
    if bool(body.reconnect_hub_root):
        try:
            node_role = str(getattr(get_ctx().config, "role", "hub") or "hub").strip().lower()
        except Exception:
            node_role = "hub"
        hub_root_authority_required = node_role == "hub"
        try:
            if node_role == "member":
                reconnect_result = await request_member_hub_reconnect(force=True)
            else:
                reconnect_result = await request_hub_root_reconnect(
                    wait_for_authority=hub_root_authority_required
                )
        except Exception as exc:
            reconnect_result = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
        if node_role == "member" and isinstance(reconnect_result, dict):
            # A promoted member starts its upstream session asynchronously.
            # Supervisor may adopt it without pre-emptively stealing the
            # active member identity, unlike a hub candidate which must prove
            # root-route authority before adoption.
            reconnect_result = dict(reconnect_result)
            reconnect_result.setdefault(
                "authority",
                {
                    "kind": "member_hub",
                    "required": False,
                    "ready": None,
                },
            )
        authority = (
            reconnect_result.get("authority")
            if isinstance(reconnect_result, dict) and isinstance(reconnect_result.get("authority"), dict)
            else {}
        )
        if not bool((reconnect_result or {}).get("ok")) or (
            hub_root_authority_required and authority.get("ready") is not True
        ):
            os.environ["ADAOS_RUNTIME_TRANSITION_ROLE"] = previous_transition_role
            if previous_shared_state_authority is None:
                os.environ.pop("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", None)
            else:
                os.environ["ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED"] = previous_shared_state_authority
            raise HTTPException(
                status_code=503,
                detail={
                    "ok": False,
                    "error": "hub_root_authority_not_ready",
                    "reconnect": reconnect_result,
                },
            )
    try:
        _promote_project_deployment_authority()
    except Exception as exc:
        os.environ["ADAOS_RUNTIME_TRANSITION_ROLE"] = previous_transition_role
        if previous_shared_state_authority is None:
            os.environ.pop("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", None)
        else:
            os.environ["ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED"] = previous_shared_state_authority
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": "project_deployment_authority_promotion_failed",
                "error_type": type(exc).__name__,
            },
        ) from exc
    os.environ["ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED"] = "1"
    from adaos.adapters.db.access_link_store import initialize_access_link_store

    promotion_error = "access_link_store_authority_promotion_failed"
    try:
        await asyncio.to_thread(initialize_access_link_store)
        promotion_error = "application_registry_authority_promotion_failed"
        await asyncio.to_thread(_start_application_registry_projection_epoch, app)
    except Exception as exc:
        os.environ["ADAOS_RUNTIME_TRANSITION_ROLE"] = previous_transition_role
        if previous_shared_state_authority is None:
            os.environ.pop("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", None)
        else:
            os.environ["ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED"] = previous_shared_state_authority
        raise HTTPException(
            status_code=503,
            detail={
                "ok": False,
                "error": promotion_error,
                "error_type": type(exc).__name__,
            },
        ) from exc
    _schedule_application_navigation_preparation(app)
    await _restore_runtime_incidents()
    service_start = _schedule_promoted_runtime_service_start(body.reason)
    migration_start = asyncio.create_task(
        _start_post_boot_skill_runtime_migration(
            app,
            reason="core_update_post_promotion",
            allow_promoted_candidate=True,
        ),
        name="promoted-runtime-skill-migration",
    )
    return {
        "ok": True,
        "accepted": True,
        "message": "candidate runtime promoted to active",
        "yjs_checkpoint_refresh": yjs_checkpoint_refresh,
        "reason": body.reason,
        "runtime": _runtime_identity_public_payload(),
        "reconnect": reconnect_result,
        "service_start": service_start,
        "migration_start": {"background": True, "scheduled": True, "task": migration_start.get_name()},
        "supervisor_handoff_unit": handoff_unit,
    }


@app.get("/api/admin/update/status", dependencies=[Depends(require_token)])
async def admin_update_status():
    status_payload, last_result, plan, slots, manifest = await asyncio.gather(
        asyncio.to_thread(read_core_update_status),
        asyncio.to_thread(read_core_update_last_result),
        asyncio.to_thread(read_core_update_plan),
        asyncio.to_thread(core_slot_status),
        asyncio.to_thread(active_slot_manifest),
    )
    return {
        "ok": True,
        "status": status_payload,
        "last_result": last_result,
        "plan": plan,
        "slots": slots,
        "active_manifest": manifest,
        "runtime": _runtime_identity_public_payload(),
    }


@app.get("/api/supervisor/public/update-status")
async def supervisor_public_update_status():
    status_payload = await _read_core_update_status_async()
    runtime_payload = _runtime_identity_public_payload()
    runtime_payload["runtime_state"] = "ready" if is_ready() else "starting"
    return {
        "ok": True,
        "status": _compact_public_update_status(status_payload),
        "runtime": runtime_payload,
        "_served_by": "runtime_public_update_status",
    }


@app.get("/api/status", dependencies=[Depends(require_token)])
async def status():
    return {
        "ok": True,
        "time": time.time(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "adaos": {
            "version": BUILD_INFO.version,
            "build_date": BUILD_INFO.build_date,
            "git_commit": getattr(BUILD_INFO, "git_commit", ""),
        },
        "lifecycle": runtime_lifecycle_snapshot(),
        "runtime": _runtime_identity_public_payload(),
    }


async def _selected_service_supervisor(name: str):
    from adaos.services.skill.service_supervisor import resolve_service_supervisor
    try:
        return await resolve_service_supervisor(name, get_service_supervisor())
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="Application runtime is transitioning or unavailable") from exc


@app.get("/api/services", dependencies=[Depends(require_token)])
async def list_services(check_health: bool = False) -> dict:
    supervisor = get_service_supervisor()
    await supervisor.refresh_discovered()
    names = supervisor.list()
    services = []
    for name in names:
        selected = await _selected_service_supervisor(name)
        await selected.refresh_discovered()
        services.append(selected.status(name, check_health=check_health))
    return {"ok": True, "services": services}


@app.get("/api/services/{name}", dependencies=[Depends(require_token)])
async def get_service_status(name: str, check_health: bool = False) -> dict:
    supervisor = await _selected_service_supervisor(name)
    await supervisor.refresh_discovered()
    status = supervisor.status(name, check_health=check_health)
    if not status:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True, "service": status}


@app.post("/api/services/{name}/start", dependencies=[Depends(require_token)])
async def start_service(name: str) -> dict:
    supervisor = await _selected_service_supervisor(name)
    await supervisor.refresh_discovered(force=True)
    try:
        await supervisor.start(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True}


@app.post("/api/services/{name}/stop", dependencies=[Depends(require_token)])
async def stop_service(name: str) -> dict:
    supervisor = await _selected_service_supervisor(name)
    await supervisor.refresh_discovered()
    # stop is idempotent; 404 only if not configured at all
    if not supervisor.status(name):
        raise HTTPException(status_code=404, detail="service not found")
    await supervisor.stop(name)
    return {"ok": True}


@app.post("/api/services/{name}/restart", dependencies=[Depends(require_token)])
async def restart_service(name: str) -> dict:
    supervisor = await _selected_service_supervisor(name)
    await supervisor.refresh_discovered(force=True)
    try:
        await supervisor.restart(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True}


class ServiceResourcePressureRequest(BaseModel):
    reason: str
    pressure: dict | None = None
    cooloff_s: float = 120.0


@app.post("/api/services/{name}/resource-pressure", dependencies=[Depends(require_token)])
async def quarantine_service_resource_pressure(name: str, body: ServiceResourcePressureRequest) -> dict:
    supervisor = await _selected_service_supervisor(name)
    try:
        return await supervisor.quarantine_resource_pressure(
            name,
            reason=body.reason,
            pressure=body.pressure,
            cooloff_s=body.cooloff_s,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")


class ServiceIssueRequest(BaseModel):
    type: str
    message: str
    details: dict | None = None


@app.get("/api/services/{name}/issues", dependencies=[Depends(require_token)])
async def get_service_issues(name: str) -> dict:
    supervisor = await _selected_service_supervisor(name)
    try:
        issues = supervisor.issues(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True, "issues": issues}


@app.post("/api/services/{name}/issue", dependencies=[Depends(require_token)])
async def inject_service_issue(name: str, body: ServiceIssueRequest) -> dict:
    supervisor = await _selected_service_supervisor(name)
    try:
        await supervisor.inject_issue(name, issue_type=body.type, message=body.message, details=body.details or {})
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True}


class ServiceSelfHealRequest(BaseModel):
    reason: str
    issue: dict | None = None


@app.post("/api/services/{name}/self-heal", dependencies=[Depends(require_token)])
async def service_self_heal(name: str, body: ServiceSelfHealRequest) -> dict:
    supervisor = await _selected_service_supervisor(name)
    try:
        result = await supervisor.self_heal(name, reason=body.reason, issue=body.issue)
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True, "result": result}


@app.get("/api/services/{name}/doctor/requests", dependencies=[Depends(require_token)])
async def get_service_doctor_requests(name: str) -> dict:
    supervisor = await _selected_service_supervisor(name)
    try:
        items = supervisor.doctor_requests(name)
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True, "requests": items}


class ServiceDoctorRequest(BaseModel):
    reason: str
    issue: dict | None = None


@app.post("/api/services/{name}/doctor/request", dependencies=[Depends(require_token)])
async def request_service_doctor(name: str, body: ServiceDoctorRequest) -> dict:
    supervisor = await _selected_service_supervisor(name)
    try:
        result = await supervisor.request_doctor(name, reason=body.reason, issue=body.issue)
    except KeyError:
        raise HTTPException(status_code=404, detail="service not found")
    return {"ok": True, "request": result}


@app.get("/api/services/{name}/doctor/reports", dependencies=[Depends(require_token)])
async def get_service_doctor_reports(name: str) -> dict:
    """
    Return persisted doctor reports produced by the in-process doctor consumer.

    Reports are stored at: state/services/<skill>/doctor_reports.json
    """
    supervisor = await _selected_service_supervisor(name)
    status = supervisor.status(name)
    if not status:
        raise HTTPException(status_code=404, detail="service not found")

    # Reuse supervisor state dir logic indirectly via ctx paths.
    ctx = getattr(supervisor, "_ctx", None) or get_ctx()
    state_raw = ctx.paths.state_dir()
    state_dir = Path(state_raw() if callable(state_raw) else state_raw)
    path = state_dir / "services" / name / "doctor_reports.json"
    if not path.exists():
        return {"ok": True, "reports": []}
    try:
        reports = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(reports, list):
            reports = []
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"failed to read doctor reports: {exc}") from exc
    return {"ok": True, "reports": reports}


# TODO deprecated use bus instead. No external interface
@app.post("/api/say", response_model=SayResponse, dependencies=[Depends(require_token)])
async def say(payload: SayRequest):
    t0 = time.perf_counter()
    _make_tts(voice=payload.voice).say(payload.text)
    dt = int((time.perf_counter() - t0) * 1000)
    return SayResponse(ok=True, duration_ms=dt)


@app.post("/api/tts/synthesize", dependencies=[Depends(require_token)])
async def tts_synthesize(payload: TtsSynthesizeRequest):
    t0 = time.perf_counter()
    try:
        audio = _synthesize_tts_audio(payload)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"tts_synthesize_failed: {exc}") from exc
    dt = int((time.perf_counter() - t0) * 1000)
    return Response(
        content=audio,
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "X-ADAOS-TTS-Duration-Ms": str(dt),
        },
    )


# --- IO console endpoint for cross-node routing ---
class SayRequestLike(BaseModel):
    text: str
    origin: dict | None = None


# TODO deprecated use bus instead. No external interface
@app.post("/api/io/console/print", dependencies=[Depends(require_token)])
async def io_console_print(payload: SayRequestLike):
    conf = get_ctx().config
    print_text(payload.text, node_id=conf.node_id)
    return {"ok": True}


# --- health endpoints (без авторизации; удобно для оркестраторов/проб) ---
@app.get("/health/live")
async def health_live():
    return {
        "ok": True,
        "adaos": {
            "version": BUILD_INFO.version,
            "build_date": BUILD_INFO.build_date,
            "git_commit": getattr(BUILD_INFO, "git_commit", ""),
        },
    }


@app.get("/health/ready")
async def health_ready():
    if not is_ready() or is_draining():
        raise HTTPException(status_code=503, detail="not ready")
    return {
        "ok": True,
        "adaos": {
            "version": BUILD_INFO.version,
            "build_date": BUILD_INFO.build_date,
            "git_commit": getattr(BUILD_INFO, "git_commit", ""),
        },
    }
