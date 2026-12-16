from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from collections.abc import Callable

from adaos.services.runtime_paths import current_state_dir


_UNSET = object()
_INVALID_LOCK_GRACE_SEC = 1.0
_RUNTIME_STATE_THREAD_LOCK = threading.RLock()


@dataclass(frozen=True, slots=True)
class MemberLinkPairing:
    hub_url: str
    hub_node_id: str
    bearer: str = field(repr=False)
    routed: bool = False


def _state_path() -> Path:
    # Runtime-state reads are used by node status and identity projections.
    # They must stay side-effect free: creating the parent on every read can
    # block the API event loop for seconds on a busy state volume.
    return (current_state_dir() / "node_runtime.json").absolute()


def _lock_path() -> Path:
    path = (_state_path().parent / "node_runtime.lock").absolute()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def runtime_state_mtime_ns() -> int | None:
    path = _state_path()
    try:
        if not path.exists():
            return None
        return int(path.stat().st_mtime_ns)
    except Exception:
        return None


def load_node_runtime_state() -> dict[str, Any]:
    path = _state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        raw = {}
    return dict(raw) if isinstance(raw, dict) else {}


def _clear_node_config_cache() -> None:
    with contextlib.suppress(Exception):
        import adaos.services.node_config as node_config_mod

        node_config_mod._NODE_CONFIG_CACHE.clear()


def _sync_runtime_display_snapshot(node_display: Any) -> None:
    """Refresh the bootstrap-owned in-memory display snapshot when available."""

    try:
        from adaos.services.agent_context import get_ctx

        conf = getattr(get_ctx(), "config", None)
        if conf is not None and hasattr(conf, "runtime_node_display"):
            setattr(
                conf,
                "runtime_node_display",
                dict(node_display) if isinstance(node_display, dict) else {},
            )
    except Exception:
        pass


def _read_lock_pid(lock_path: Path) -> int | None:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
    except Exception:
        return None
    try:
        value = int(raw)
    except Exception:
        return None
    return value if value > 0 else None


def _pid_is_alive(pid: int) -> bool:
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_process = kernel32.OpenProcess
            open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_process.restype = wintypes.HANDLE
            get_exit_code = kernel32.GetExitCodeProcess
            get_exit_code.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            get_exit_code.restype = wintypes.BOOL
            close_handle = kernel32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL

            handle = open_process(0x1000, False, int(pid))
            if not handle:
                # Access denied still proves that the process exists.
                return ctypes.get_last_error() == 5
            try:
                exit_code = wintypes.DWORD()
                if not get_exit_code(handle, ctypes.byref(exit_code)):
                    return True
                return int(exit_code.value) == 259
            finally:
                close_handle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True
    return True


def _clear_stale_runtime_state_lock(lock_path: Path) -> bool:
    pid = _read_lock_pid(lock_path)
    if pid is not None:
        if _pid_is_alive(pid):
            return False
    else:
        # os.open(O_EXCL) creates the file before the owner can write its PID.
        # Treat a fresh empty file as an in-progress acquisition, not stale.
        try:
            if time.time() - lock_path.stat().st_mtime < _INVALID_LOCK_GRACE_SEC:
                return False
        except FileNotFoundError:
            return True
        except OSError:
            return False
    with contextlib.suppress(FileNotFoundError):
        lock_path.unlink()
        return True
    return False


@contextlib.contextmanager
def _runtime_state_lock(*, timeout_sec: float = 5.0):
    with _RUNTIME_STATE_THREAD_LOCK:
        lock_path = _lock_path()
        deadline = time.time() + max(0.1, float(timeout_sec))
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                if _clear_stale_runtime_state_lock(lock_path):
                    continue
                if time.time() >= deadline:
                    raise TimeoutError(f"timed out acquiring runtime state lock: {lock_path}")
                time.sleep(0.05)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            yield
        finally:
            release_deadline = time.time() + 1.0
            while True:
                try:
                    lock_path.unlink()
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    if time.time() >= release_deadline:
                        raise
                    time.sleep(0.01)


def _write_text_atomically(path: Path, text: str) -> None:
    tmp_path = path.with_name(f"{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    tmp_path.write_text(text, encoding="utf-8")
    deadline = time.time() + 1.0
    try:
        while True:
            try:
                tmp_path.replace(path)
                return
            except PermissionError:
                if time.time() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


def mutate_node_runtime_state(updater: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Mutate one runtime-state field without racing identity/link writers."""
    with _runtime_state_lock():
        payload = load_node_runtime_state()
        before = json.dumps(payload, sort_keys=True)
        updater(payload)
        changed = json.dumps(payload, sort_keys=True) != before
        if changed:
            payload["updated_at"] = time.time()
            _write_text_atomically(_state_path(), json.dumps(payload, ensure_ascii=False, indent=2))
    if changed:
        _clear_node_config_cache()
    return payload


def save_node_runtime_state(
    *,
    hub_url: str | None | object = _UNSET,
    role: str | None | object = _UNSET,
    token: str | None | object = _UNSET,
    member_hub_token: str | None | object = _UNSET,
    member_link_pairing: MemberLinkPairing | None | object = _UNSET,
    nats: dict[str, Any] | None | object = _UNSET,
    node_display: dict[str, Any] | None | object = _UNSET,
) -> dict[str, Any]:
    path = _state_path()
    with _runtime_state_lock():
        payload = load_node_runtime_state()
        if hub_url is not _UNSET:
            value = str(hub_url or "").strip()
            if value:
                payload["hub_url"] = value
            else:
                payload.pop("hub_url", None)
        if token is not _UNSET:
            value = str(token or "").strip()
            if value:
                payload["token"] = value
            else:
                payload.pop("token", None)
        if member_hub_token is not _UNSET:
            value = str(member_hub_token or "").strip()
            if value:
                payload["member_hub_token"] = value
            else:
                payload.pop("member_hub_token", None)
        if isinstance(member_link_pairing, MemberLinkPairing):
            payload["member_link_pairing"] = {
                "hub_url": member_link_pairing.hub_url,
                "hub_node_id": member_link_pairing.hub_node_id,
                "bearer": member_link_pairing.bearer,
                **({"routed": True} if member_link_pairing.routed else {}),
            }
        elif member_link_pairing is None or (role is not _UNSET and role != "member"):
            payload.pop("member_link_pairing", None)
        if role is not _UNSET:
            value = str(role or "").strip().lower()
            if value in {"hub", "member"}:
                payload["role"] = value
            else:
                payload.pop("role", None)
        if nats is not _UNSET:
            if isinstance(nats, dict) and nats:
                payload["nats"] = dict(nats)
            else:
                payload.pop("nats", None)
        if node_display is not _UNSET:
            if isinstance(node_display, dict) and node_display:
                payload["node_display"] = dict(node_display)
            else:
                payload.pop("node_display", None)
        payload["updated_at"] = time.time()
        _write_text_atomically(path, json.dumps(payload, ensure_ascii=False, indent=2))
    _clear_node_config_cache()
    if node_display is not _UNSET:
        _sync_runtime_display_snapshot(node_display)
    return dict(payload)


def load_node_display_runtime_state() -> dict[str, Any]:
    payload = load_node_runtime_state()
    node_display = payload.get("node_display")
    return dict(node_display) if isinstance(node_display, dict) else {}


def load_member_link_pairing() -> MemberLinkPairing | None:
    pairing = load_node_runtime_state().get("member_link_pairing")
    if pairing is None:
        return None
    if (not isinstance(pairing, dict) or not isinstance(pairing.get("routed", False), bool)
            or not all(isinstance(pairing.get(key), str) and pairing[key] for key in ("hub_url", "hub_node_id", "bearer"))):
        raise ValueError("member_link_pairing_invalid")
    return MemberLinkPairing(pairing["hub_url"], pairing["hub_node_id"], pairing["bearer"],
                             routed=pairing.get("routed") is True)


def load_member_hub_token() -> str | None:
    payload = load_node_runtime_state()
    token = payload.get("member_hub_token")
    if not isinstance(token, str):
        return None
    value = token.strip()
    return value or None


def load_nats_runtime_config() -> dict[str, Any]:
    payload = load_node_runtime_state()
    nats = payload.get("nats")
    return dict(nats) if isinstance(nats, dict) else {}


def save_nats_runtime_config(
    *,
    ws_url: str | None = None,
    user: str | None = None,
    password: str | None = None,
    alias: str | None | object = _UNSET,
) -> dict[str, Any]:
    current = load_nats_runtime_config()
    next_payload = dict(current)
    ws_value = str(ws_url or "").strip()
    user_value = str(user or "").strip()
    pass_value = str(password or "").strip()
    if ws_value:
        next_payload["ws_url"] = ws_value
    else:
        next_payload.pop("ws_url", None)
    if user_value:
        next_payload["user"] = user_value
    else:
        next_payload.pop("user", None)
    if pass_value:
        next_payload["pass"] = pass_value
    else:
        next_payload.pop("pass", None)
    if alias is not _UNSET:
        alias_value = str(alias or "").strip()
        if alias_value:
            next_payload["alias"] = alias_value
        else:
            next_payload.pop("alias", None)
    save_node_runtime_state(nats=next_payload or None)
    return next_payload


def migrate_legacy_nats_runtime_config(*, base_dir: Path | None = None, clear_legacy: bool = True) -> dict[str, Any]:
    try:
        from adaos.services.capacity import _load_node_yaml, _save_node_yaml
    except Exception:
        return load_nats_runtime_config()

    try:
        payload = _load_node_yaml(base_dir)
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        return load_nats_runtime_config()

    legacy_nats = payload.get("nats")
    if not isinstance(legacy_nats, dict) or not legacy_nats:
        return load_nats_runtime_config()

    subnet_id = str(
        payload.get("subnet_id")
        or ((payload.get("subnet") or {}).get("id") if isinstance(payload.get("subnet"), dict) else "")
        or ""
    ).strip() or None
    alias = str(legacy_nats.get("alias") or "").strip() or None
    if alias:
        with contextlib.suppress(Exception):
            from adaos.services.subnet_alias import load_subnet_alias, save_subnet_alias

            if not load_subnet_alias(subnet_id=subnet_id):
                save_subnet_alias(alias, subnet_id=subnet_id)

    current = load_nats_runtime_config()
    current_has_credentials = any(str(current.get(key) or "").strip() for key in ("ws_url", "user", "pass"))
    if not current_has_credentials:
        save_nats_runtime_config(
            ws_url=str(legacy_nats.get("ws_url") or "").strip() or None,
            user=str(legacy_nats.get("user") or "").strip() or None,
            password=str(legacy_nats.get("pass") or "").strip() or None,
        )
    if clear_legacy:
        next_payload = dict(payload)
        next_payload.pop("nats", None)
        with contextlib.suppress(Exception):
            _save_node_yaml(next_payload, base_dir)
    return load_nats_runtime_config()
