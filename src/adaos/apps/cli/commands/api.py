# Local node lifecycle commands delegate exclusively to the Supervisor.
import errno
import gc
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import psutil
import typer
from click.core import ParameterSource

from adaos.services.agent_context import get_ctx
from adaos.services.node_config import load_config
from adaos.services.runtime_paths import current_base_dir
from adaos.services.storage_hygiene import managed_storage_run

app = typer.Typer(help="Supervised local AdaOS node lifecycle")


def _parse_windows_tcp_excluded_ranges(output: str) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    for line in str(output or "").splitlines():
        parts = line.strip().replace("*", " ").split()
        if len(parts) < 2:
            continue
        try:
            start = int(parts[0])
            end = int(parts[1])
        except ValueError:
            continue
        if 0 <= start <= end <= 65535:
            ranges.append((start, end))
    return ranges



def _parse_windows_dynamic_port_range(output: str) -> dict[str, int] | None:
    start: int | None = None
    count: int | None = None
    for line in str(output or "").splitlines():
        if "Start Port" in line:
            try:
                start = int(line.rsplit(":", 1)[1].strip())
            except Exception:
                start = None
        elif "Number of Ports" in line:
            try:
                count = int(line.rsplit(":", 1)[1].strip())
            except Exception:
                count = None
    if start is None or count is None or count <= 0:
        return None
    return {"start": start, "count": count, "end": start + count - 1}



def _windows_tcp_dynamic_range(family: str = "ipv4") -> dict[str, int] | None:
    if os.name != "nt":
        return None
    try:
        completed = subprocess.run(
            ["netsh", "interface", family, "show", "dynamicportrange", "protocol=tcp"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    return _parse_windows_dynamic_port_range(completed.stdout)



def _windows_tcp_excluded_ranges_for_host(host: str) -> list[tuple[int, int]]:
    if os.name != "nt":
        return []
    normalized = str(host or "").strip()
    family = "ipv6" if ":" in normalized and normalized not in {"0.0.0.0"} else "ipv4"
    try:
        completed = subprocess.run(
            ["netsh", "interface", family, "show", "excludedportrange", "protocol=tcp"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
    except Exception:
        return []
    if completed.returncode != 0:
        return []
    return _parse_windows_tcp_excluded_ranges(completed.stdout)



def _tcp_exclusion_for_port(host: str, port: int) -> tuple[int, int] | None:
    target = int(port)
    for start, end in _windows_tcp_excluded_ranges_for_host(host):
        if start <= target <= end:
            return start, end
    return None



def _write_api_bind_diagnostic(payload: dict[str, object]) -> str | None:
    try:
        root = current_base_dir() / "diagnostics"
        stamp = time.strftime("%Y%m%d-%H%M%S")
        port = int(payload.get("port") or 0)
        run = root / f"api-bind-preflight-{stamp}-{port}-{uuid.uuid4().hex[:8]}"
        with managed_storage_run(run, owner="api.bind_preflight", retention_class="evidence", success_retain_seconds=None) as directory:
            path = directory / "report.json"
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        return str(path)
    except Exception:
        return None



def _api_bind_diagnostic_snapshot(
    host: str,
    port: int,
    *,
    probe: dict[str, object] | None = None,
    repair: dict[str, object] | None = None,
) -> dict[str, object]:
    owner_pid = _find_listening_server_pid(host, int(port))
    snapshot: dict[str, object] = {
        "schema_version": "adaos.api_bind_preflight.v1",
        "host": host,
        "port": int(port),
        "platform": sys.platform,
        "probe": probe or _probe_api_bind_availability(host, int(port)),
        "listener_pid": owner_pid,
        "timestamp": time.time(),
    }
    if repair is not None:
        snapshot["repair"] = repair
    if os.name == "nt":
        excluded = _windows_tcp_excluded_ranges_for_host(host)
        snapshot["windows"] = {
            "ipv4_dynamic_range": _windows_tcp_dynamic_range("ipv4"),
            "ipv6_dynamic_range": _windows_tcp_dynamic_range("ipv6"),
            "tcp_excluded_ranges": [[start, end] for start, end in excluded],
            "target_excluded_range": list(_tcp_exclusion_for_port(host, int(port)) or []),
        }
    return snapshot



def _probe_api_bind_availability(host: str, port: int) -> dict[str, object]:
    excluded = _tcp_exclusion_for_port(host, port)
    if excluded is not None:
        start, end = excluded
        return {
            "ok": False,
            "phase": "bind_port_exclusion",
            "error": "PortExcluded",
            "message": f"TCP port {int(port)} is reserved by Windows excluded port range {start}-{end}",
            "host": host,
            "port": int(port),
            "range": [start, end],
        }
    bind_host = str(host or "127.0.0.1").strip() or "127.0.0.1"
    family = socket.AF_INET6 if ":" in bind_host and bind_host not in {"0.0.0.0"} else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((bind_host, int(port)))
        return {"ok": True, "host": host, "port": int(port)}
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        code = int(winerror or getattr(exc, "errno", 0) or 0)
        if code in {errno.EADDRINUSE, 10048}:
            owner_pid = _find_listening_server_pid(host, port)
            if owner_pid:
                return {"ok": True, "host": host, "port": int(port), "occupied_by": int(owner_pid)}
        error = "PermissionDenied" if code in {errno.EACCES, 10013} else type(exc).__name__
        return {
            "ok": False,
            "phase": "bind_probe",
            "error": error,
            "message": str(exc),
            "host": host,
            "port": int(port),
            "errno": code,
        }
    finally:
        try:
            sock.close()
        except Exception:
            pass



def _uvicorn_loop_mode() -> str:
    if os.name != "nt":
        return "auto"
    raw = os.getenv("ADAOS_WIN_SELECTOR_LOOP")
    enabled = False
    if raw is not None:
        val = str(raw).strip().lower()
        if val in {"1", "true", "on", "yes"}:
            enabled = True
        elif val in {"0", "false", "off", "no"}:
            enabled = False
    # Keep the diagnostic selector override. The normal Windows loop preserves
    # Proactor subprocess support and can continue accepting after a lost peer.
    if enabled:
        # Uvicorn's Windows "asyncio" path hardcodes ProactorEventLoop.
        # `loop="none"` falls back to asyncio.new_event_loop(), which respects
        # the process-wide event loop policy we set in the CLI / API server.
        return "none"
    return "adaos.apps.api.windows_loop:create_api_loop"



def _is_local_url(url: str | None) -> bool:
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}



def _advertise_base(host: str, port: int) -> str:
    advertised_host = (host or "").strip() or "127.0.0.1"
    if advertised_host in {"0.0.0.0", "::", "[::]"}:
        advertised_host = "127.0.0.1"
    elif ":" in advertised_host and not advertised_host.startswith("["):
        advertised_host = f"[{advertised_host}]"
    return f"http://{advertised_host}:{int(port)}"



def _configure_runtime_endpoint_env(*, advertised_base: str, launch_mode: str) -> None:
    parsed = urlparse(str(advertised_base or "").strip())
    runtime_host = str(parsed.hostname or "127.0.0.1").strip() or "127.0.0.1"
    runtime_port = int(parsed.port or 0)
    if runtime_port <= 0:
        raise ValueError(f"runtime endpoint requires an explicit port: {advertised_base!r}")
    os.environ["ADAOS_SELF_BASE_URL"] = str(advertised_base).rstrip("/")
    os.environ["ADAOS_RUNTIME_HOST"] = runtime_host
    os.environ["ADAOS_RUNTIME_PORT"] = str(runtime_port)
    os.environ["ADAOS_RUNTIME_LAUNCH_MODE"] = str(launch_mode or "api_serve")



def _configured_local_api_url(conf) -> str | None:
    if conf is None:
        return None
    local_api_url = str(getattr(conf, "local_api_url", "") or "").strip()
    if _is_local_url(local_api_url):
        return local_api_url
    return None



def _resolve_bind(
    conf,
    host: str,
    port: int,
    *,
    explicit_host: bool = False,
    explicit_port: bool = False,
) -> tuple[str, int]:
    role = str(getattr(conf, "role", "") or "").strip().lower() if conf is not None else ""
    if role != "hub":
        return host, int(port)
    if str(os.getenv("ADAOS_SUPERVISOR_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}:
        # Supervisor-managed runtimes already pass the slot-specific port explicitly.
        # Do not override it from persisted local_api_url, or slot A can get pulled onto slot B's port.
        return host, int(port)
    if explicit_host or explicit_port:
        return host, int(port)
    if host != "127.0.0.1" or int(port) != 8777:
        return host, int(port)
    local_api_url = _configured_local_api_url(conf)
    if not local_api_url:
        return host, int(port)
    try:
        parsed = urlparse(local_api_url)
        if parsed.hostname and parsed.port:
            return parsed.hostname, int(parsed.port)
    except Exception:
        pass
    return host, int(port)



def _resolve_stop_bind(conf) -> tuple[str, int] | None:
    if conf is None:
        return None
    local_api_url = _configured_local_api_url(conf)
    if not local_api_url:
        return None
    try:
        parsed = urlparse(local_api_url)
    except Exception:
        return None
    hostname = str(parsed.hostname or "").strip()
    if not hostname or not parsed.port or not _is_local_url(local_api_url):
        return None
    return hostname, int(parsed.port)



def _state_dir() -> Path:
    raw = get_ctx().paths.state_dir()
    path = raw() if callable(raw) else raw
    out = Path(path)
    out.mkdir(parents=True, exist_ok=True)
    return out



def _pidfile_path(host: str, port: int) -> Path:
    safe_host = str(host or "127.0.0.1").replace(":", "_").replace("/", "_").replace("\\", "_")
    root = _state_dir() / "api"
    root.mkdir(parents=True, exist_ok=True)
    return root / f"serve-{safe_host}-{int(port)}.json"



def _read_pidfile(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None



def _write_pidfile(path: Path, *, host: str, port: int, advertised_base: str, owner: str | None = None) -> None:
    _prune_stale_api_pidfiles(path.parent)
    payload = {
        "pid": os.getpid(),
        "host": host,
        "port": int(port),
        "advertised_base": advertised_base,
        "owner": str(owner or _current_launch_owner()),
        "launch_mode": str(os.getenv("ADAOS_RUNTIME_LAUNCH_MODE") or os.getenv("ADAOS_AUTOSTART_MODE") or ""),
        "started_at": time.time(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")



def _pidfile_has_live_adaos_owner(data: dict | None) -> bool:
    try:
        pid = int((data or {}).get("pid") or 0)
    except Exception:
        return False
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
    except psutil.Error:
        return False
    return _process_kind(proc) in {"api_serve", "checkout_runner", "autostart_runner", "supervisor"}



def _prune_stale_api_pidfiles(api_dir: Path) -> list[Path]:
    """Remove discovery records whose AdaOS runtime owner no longer exists."""

    removed: list[Path] = []
    try:
        candidates = list(api_dir.glob("serve-*.json"))
    except Exception:
        return removed
    for candidate in candidates:
        data = _read_pidfile(candidate)
        if _pidfile_has_live_adaos_owner(data):
            continue
        try:
            candidate.unlink(missing_ok=True)
            removed.append(candidate)
        except Exception:
            continue
    return removed



def _host_matches_listener(bind_host: str, listener_host: str | None) -> bool:
    host = str(bind_host or "").strip().lower()
    other = str(listener_host or "").strip().lower()
    if not host or host in {"0.0.0.0", "::", "[::]"}:
        return True
    if host == other:
        return True
    local_any = {"0.0.0.0", "::", "[::]"}
    loopbacks = {"127.0.0.1", "::1", "localhost"}
    if host in loopbacks and (other in loopbacks or other in local_any):
        return True
    return False



def _process_cmdline(proc: psutil.Process) -> list[str]:
    try:
        return [str(part) for part in proc.cmdline()]
    except Exception:
        return []



def _process_kind(proc: psutil.Process) -> str | None:
    cmdline = [part.lower() for part in _process_cmdline(proc)]
    joined = " ".join(cmdline)
    if "adaos" not in joined:
        return None
    if "adaos.apps.supervisor" in joined:
        return "supervisor"
    if "adaos.apps.checkout_runner" in joined:
        return "checkout_runner"
    if "adaos.apps.autostart_runner" in joined:
        return "autostart_runner"
    if "serve" in joined and (("api" in joined) or "adaos.apps.cli.commands.api" in joined):
        return "api_serve"
    return None



def _process_looks_like_adaos_api(proc: psutil.Process) -> bool:
    return _process_kind(proc) is not None



def _current_launch_owner() -> str:
    if str(os.getenv("ADAOS_AUTOSTART_MODE") or "").strip() or str(os.getenv("ADAOS_AUTOSTART_MANAGED") or "").strip():
        return "autostart"
    return "api"



def _cmdline_option_value(cmdline: list[str], option: str) -> str | None:
    opt = str(option or "").strip().lower()
    if not opt:
        return None
    for idx, part in enumerate(cmdline):
        item = str(part or "").strip()
        lower = item.lower()
        if lower == opt:
            if idx + 1 < len(cmdline):
                value = str(cmdline[idx + 1] or "").strip()
                return value or None
            return None
        prefix = f"{opt}="
        if lower.startswith(prefix):
            value = item[len(prefix) :].strip()
            return value or None
    return None



def _process_matches_bind(proc: psutil.Process, host: str, port: int) -> bool:
    cmdline = _process_cmdline(proc)
    if not cmdline:
        return False
    if not _process_looks_like_adaos_api(proc):
        return False
    raw_port = _cmdline_option_value(cmdline, "--port")
    try:
        cmd_port = int(str(raw_port or "").strip() or "8777")
    except Exception:
        return False
    if cmd_port != int(port):
        return False
    cmd_host = _cmdline_option_value(cmdline, "--host") or "127.0.0.1"
    return _host_matches_listener(host, cmd_host)



def _current_process_family_pids() -> set[int]:
    protected: set[int] = {os.getpid()}
    try:
        current = psutil.Process(os.getpid())
    except psutil.Error:
        return protected
    try:
        for proc in current.parents():
            pid = int(getattr(proc, "pid", 0) or 0)
            if pid > 0:
                protected.add(pid)
    except psutil.Error:
        pass
    try:
        for proc in current.children(recursive=True):
            pid = int(getattr(proc, "pid", 0) or 0)
            if pid > 0:
                protected.add(pid)
    except psutil.Error:
        pass
    return protected



def _find_matching_server_pids(host: str, port: int, *, protected_pids: set[int] | None = None) -> list[int]:
    matches: list[int] = []
    blocked = protected_pids or set()
    try:
        for proc in psutil.process_iter(["pid", "cmdline"]):
            pid = int(proc.info.get("pid") or 0)
            if pid <= 0 or pid == os.getpid() or pid in blocked:
                continue
            if _process_matches_bind(proc, host, port):
                matches.append(pid)
    except Exception:
        return matches
    return matches



def _find_listening_server_pid(host: str, port: int) -> int | None:
    gc_was_enabled = False
    try:
        if _y_py_loaded():
            gc_was_enabled = gc.isenabled()
            if gc_was_enabled:
                gc.disable()
        for conn in psutil.net_connections(kind="inet"):
            if conn.status != psutil.CONN_LISTEN:
                continue
            laddr = getattr(conn, "laddr", None)
            if not laddr or int(getattr(laddr, "port", 0) or 0) != int(port):
                continue
            listener_host = getattr(laddr, "ip", None) or getattr(laddr, "host", None)
            if not _host_matches_listener(host, listener_host):
                continue
            pid = int(conn.pid or 0)
            if pid > 0:
                return pid
    except Exception:
        return None
    finally:
        if gc_was_enabled:
            try:
                gc.enable()
            except Exception:
                pass
    return None



def _y_py_loaded() -> bool:
    try:
        return any(name == "y_py" or name.startswith("y_py.") for name in sys.modules)
    except Exception:
        return False



def _cleanup_pidfile(path: Path) -> None:
    try:
        data = _read_pidfile(path)
        if int((data or {}).get("pid") or 0) == os.getpid():
            path.unlink(missing_ok=True)
    except Exception:
        pass




def serve_supervised_node(
    ctx: typer.Context, *, host: str, port: int, token: str | None,
    foreground: bool, checkout: bool,
) -> None:
    from adaos.apps.cli.supervised_node import LocalSupervisor, checkout_source

    try:
        conf = load_config()
        explicit_host = ctx.get_parameter_source("host") == ParameterSource.COMMANDLINE
        explicit_port = ctx.get_parameter_source("port") == ParameterSource.COMMANDLINE
        # This is an operator's node start, not a Supervisor worker launch.
        # Honour the node's configured local endpoint when no bind override
        # was supplied, also with ADAOS_SUPERVISOR_ENABLED=1 in dev.
        saved_bind = _resolve_stop_bind(conf) if not (explicit_host or explicit_port) else None
        if saved_bind:
            host, port = saved_bind
        else:
            host, port = _resolve_bind(conf, host, port, explicit_host=explicit_host, explicit_port=explicit_port)
        source = checkout_source() if checkout else None
        status = LocalSupervisor(token=token).start(source=source, host=host, port=port, foreground=foreground)
        typer.echo(f"AdaOS {status.get('runtime_state')} at {status.get('runtime_url')}")
    except (RuntimeError, ValueError, OSError) as exc:
        typer.secho(f"[AdaOS] {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from None


@app.command("serve")
def serve(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8777, "--port"),
    token: str | None = typer.Option(None, "--token", help="Override local control token"),
    foreground: bool = typer.Option(False, "--foreground", help="Attach the common Supervisor to this console"),
):
    """Start the node through its Supervisor (checkout in dev, slots in prod)."""
    from adaos.services.core_update_policy import current_env_type
    serve_supervised_node(ctx, host=host, port=port, token=token, foreground=foreground,
                          checkout=current_env_type() == "dev")


@app.command("stop")
def stop():
    """Stop the entire node, including sidecar; retain local Supervisor control."""
    from adaos.apps.cli.supervised_node import LocalSupervisor
    try:
        LocalSupervisor().stop()
        typer.echo("Stopped AdaOS node")
    except (RuntimeError, ValueError, OSError) as exc:
        typer.secho(f"[AdaOS] {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from None


@app.command("restart")
def restart():
    """Retire and replace Core without restarting the realtime sidecar."""
    from adaos.apps.cli.supervised_node import LocalSupervisor
    try:
        status = LocalSupervisor().restart()
        typer.echo(f"Restarted AdaOS Core at {status.get('runtime_url')}")
    except (RuntimeError, ValueError, OSError) as exc:
        typer.secho(f"[AdaOS] {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from None


if __name__ == "__main__":
    app()
