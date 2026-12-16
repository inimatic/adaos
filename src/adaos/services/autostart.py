from __future__ import annotations

import os
import platform
import re
import socket
import subprocess
import sys
import json
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Mapping, Sequence, cast
from urllib.parse import urlparse

import psutil
import requests

from adaos.build_info import BUILD_INFO
from adaos.apps.supervisor_runtime.source import CheckoutRuntimeSource, CHECKOUT_SOURCE_MODE, MANAGED_SLOT_SOURCE_MODE, SOURCE_MODE_ENV
from adaos.adapters.fs.path_provider import PathProvider
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.core_slots import active_slot, activate_slot, read_slot_manifest, slot_dir
from adaos.services.env_policy import truthy
from adaos.services.process_resource_policy import WINDOWS_TASK_PRIORITY, LINUX_SERVICE_PRIORITY
from adaos.services.runtime_paths import current_control_python, current_control_repo_root, current_state_dir, is_core_slot_path
from adaos.services.runtime_topology import (
    DEFAULT_LOOPBACK_HOST,
    DEFAULT_RUNTIME_PORT,
    DEFAULT_SUPERVISOR_PORT,
    runtime_fallback_http_bases,
)
from adaos.services.node_config import load_config
from adaos.services.settings import Settings, _parse_env_file


@dataclass(frozen=True, slots=True)
class AutostartSpec:
    name: str
    argv: tuple[str, ...]
    env: dict[str, str]


@dataclass(slots=True)
class _AutostartPathContext:
    settings: Settings
    paths: PathProvider


_LINUX_CLI_SHIM_MARKER = "Managed by AdaOS autostart"
_LINUX_CLI_SHIM_ENV_KEYS = {
    "ADAOS_BASE_DIR",
    "ADAOS_PROFILE",
    "ADAOS_AUTOSTART_MANAGED",
    "ADAOS_SHARED_DOTENV_PATH",
    "ADAOS_ROOT_REPO_ROOT",
    "ADAOS_SUPERVISOR_HOST",
    "ADAOS_SUPERVISOR_PORT",
    "PYTHONPATH",
}
_AUTOSTART_PASSTHROUGH_ENV_KEYS = (
    "ADAOS_DEV_ALLOW_CORE_UPDATE",
    "ADAOS_CORE_UPDATE_SOURCE_MODE",
    "ADAOS_CORE_UPDATE_SOURCE_ARCHIVE_URL",
    "ADAOS_CORE_UPDATE_SOURCE_ARCHIVE_URL_TEMPLATE",
    "ADAOS_CORE_UPDATE_SOURCE_ARCHIVE_SHA256",
    "ADAOS_CORE_UPDATE_ARCHIVE_URL",
    "ADAOS_CORE_UPDATE_ARCHIVE_URL_TEMPLATE",
    "ADAOS_CORE_UPDATE_ARCHIVE_SHA256",
    "ADAOS_CORE_UPDATE_ARCHIVE_AUTHORIZATION",
    "ADAOS_CORE_UPDATE_ARCHIVE_TOKEN",
    "ADAOS_CORE_UPDATE_REPO_URL",
    "ADAOS_REALTIME_ENABLE",
    "ADAOS_REALTIME_IMPLEMENTATION",
    "ADAOS_REALTIME_GO_BINARY",
    "ADAOS_REALTIME_RTC_OWNER",
    "ADAOS_REALTIME_ROOT_ROUTE_V1",
    "HUB_REALTIME_ENABLE",
    "ADAOS_REALTIME_ROUTE_PROXY_ENABLE",
    "ADAOS_REALTIME_ALLOW_API_FALLBACK",
    "ADAOS_REALTIME_ALLOW_TCP_FALLBACK",
    "ADAOS_REALTIME_PREFER_DEDICATED",
    "ADAOS_REALTIME_ROUTE_WS_PORT",
    "ADAOS_REALTIME_ROUTE_YWS_PORT",
    "ADAOS_REALTIME_ROUTE_RECONNECT_DELAY_S",
    "ADAOS_REALTIME_ROUTE_HANDSHAKE_TIMEOUT_S",
    "ADAOS_REALTIME_ROUTE_QUEUE_LIMIT",
    "ADAOS_REALTIME_REMOTE_WS_URL",
    "ADAOS_REALTIME_REMOTE_WS_ALT",
    "HUB_NATS_TRANSPORT",
    "HUB_NATS_PREFER_DEDICATED",
)
_HUB_DEFAULT_SIDECAR_ENV_KEYS = {
    "ADAOS_REALTIME_ENABLE",
    "HUB_REALTIME_ENABLE",
    "ADAOS_REALTIME_ROUTE_PROXY_ENABLE",
}


def _truthy_env(value: str | None) -> bool:
    return truthy(value, default=False)


def _runtime_role(ctx: AgentContext | None = None) -> str | None:
    try:
        conf = load_config(ctx=ctx)
    except Exception:
        return None
    return str(getattr(conf, "role", "") or "").strip().lower() or None


def _home() -> Path:
    return Path.home().expanduser().resolve()


def _is_windows() -> bool:
    return os.name == "nt"


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _is_linux() -> bool:
    return sys.platform.startswith("linux")


def _linux_euid() -> int | None:
    try:
        return int(os.geteuid())  # type: ignore[attr-defined]
    except Exception:
        return None


def _linux_is_root() -> bool:
    return _linux_euid() == 0


def _base_dir_from_spec(ctx: AgentContext, spec: AutostartSpec | None = None) -> Path:
    raw = str((spec.env.get("ADAOS_BASE_DIR") if spec else "") or "").strip()
    if raw:
        try:
            return Path(raw).expanduser().resolve()
        except Exception:
            pass
    return ctx.paths.base_dir()


def _service_settings(ctx: AgentContext) -> Settings:
    settings = getattr(ctx, "settings", None)
    profile = str(getattr(settings, "profile", "default") or "default")
    base_dir = ctx.paths.base_dir()
    base_dir = base_dir() if callable(base_dir) else base_dir
    base_dir = Path(base_dir).expanduser().resolve()

    shared_dotenv = _shared_dotenv_path(ctx)
    if shared_dotenv is None:
        if isinstance(settings, Settings):
            return settings.with_overrides(base_dir=base_dir, profile=profile)
        return Settings.from_sources().with_overrides(base_dir=base_dir, profile=profile)

    try:
        env_file_vars = _parse_env_file(str(shared_dotenv))
        profile = str(env_file_vars.get("ADAOS_PROFILE", "") or "").strip() or profile
        override_base = str(env_file_vars.get("ADAOS_BASE_DIR", "") or "").strip()
        legacy_base = str(env_file_vars.get("BASE_DIR", "") or "").strip()
        if override_base:
            base_dir = Path(override_base).expanduser().resolve()
        elif legacy_base:
            base_dir = Path(legacy_base).expanduser().resolve()
        if isinstance(settings, Settings):
            return settings.with_overrides(base_dir=base_dir, profile=profile)
        return Settings.from_sources(env_file=str(shared_dotenv)).with_overrides(base_dir=base_dir, profile=profile)
    except Exception:
        if isinstance(settings, Settings):
            return settings.with_overrides(base_dir=base_dir, profile=profile)
        return Settings.from_sources().with_overrides(base_dir=base_dir, profile=profile)


def default_spec(
    ctx: AgentContext,
    *,
    host: str = DEFAULT_LOOPBACK_HOST,
    port: int = DEFAULT_RUNTIME_PORT,
    token: str | None = None,
    checkout: CheckoutRuntimeSource | None = None,
) -> AutostartSpec:
    service_settings = _service_settings(ctx)
    base_dir = service_settings.base_dir
    profile = getattr(service_settings, "profile", getattr(ctx.settings, "profile", "default"))
    shared_dotenv = _shared_dotenv_path(ctx)
    repo_root = checkout.repo_root if checkout else _repo_root(ctx, shared_dotenv=shared_dotenv)
    control_python = checkout.python if checkout else current_control_python(repo_root)
    argv = (
        str(control_python),
        "-m",
        "adaos.apps.supervisor",
        "--host",
        host,
        "--port",
        str(int(port)),
    )
    env = {
        "ADAOS_BASE_DIR": str(base_dir),
        "ADAOS_PROFILE": str(profile),
        "ADAOS_AUTOSTART_MANAGED": "1",
        SOURCE_MODE_ENV: CHECKOUT_SOURCE_MODE if checkout else MANAGED_SLOT_SOURCE_MODE,
    }
    if shared_dotenv:
        env["ADAOS_SHARED_DOTENV_PATH"] = str(shared_dotenv)
    env_file_vars: dict[str, str] = {}
    if shared_dotenv is not None:
        try:
            env_file_vars = _parse_env_file(str(shared_dotenv))
        except Exception:
            env_file_vars = {}
    role = _runtime_role(ctx)
    for key in _AUTOSTART_PASSTHROUGH_ENV_KEYS:
        value = str(os.getenv(key) or env_file_vars.get(key) or "").strip()
        if value:
            if role == "hub" and key in _HUB_DEFAULT_SIDECAR_ENV_KEYS and _truthy_env(value):
                continue
            env[key] = value
    if repo_root is not None:
        env["ADAOS_ROOT_REPO_ROOT"] = str(repo_root)
        root_source = (repo_root / "src").resolve()
        pythonpath_entries = [str(root_source)]
        existing_pythonpath = str(os.getenv("PYTHONPATH") or "").strip()
        if existing_pythonpath:
            for entry in existing_pythonpath.split(os.pathsep):
                candidate = str(entry or "").strip()
                if not candidate:
                    continue
                try:
                    candidate_path = Path(candidate).expanduser().resolve()
                except Exception:
                    candidate_path = None
                if candidate_path == root_source:
                    continue
                if candidate_path is not None and is_core_slot_path(candidate_path, base_dir=base_dir):
                    continue
                pythonpath_entries.append(candidate)
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(pythonpath_entries))
    env.setdefault("ADAOS_SUPERVISOR_HOST", DEFAULT_LOOPBACK_HOST)
    env.setdefault("ADAOS_SUPERVISOR_PORT", str(DEFAULT_SUPERVISOR_PORT))
    resolved_token = str(token or _default_control_token(ctx) or "").strip()
    if resolved_token:
        env["ADAOS_TOKEN"] = resolved_token
    if checkout:
        env = checkout.environment(env)
        env["ADAOS_REALTIME_CODE_UPGRADE_POLICY"] = "maintenance"
        argv += ("--checkout", str(checkout.repo_root), "--checkout-python", str(checkout.python))
    return AutostartSpec(name="adaos", argv=argv, env=env)


def _default_control_token(ctx: AgentContext | None = None) -> str | None:
    raw = str(os.getenv("ADAOS_TOKEN") or os.getenv("ADAOS_HUB_TOKEN") or os.getenv("HUB_TOKEN") or "").strip()
    if raw:
        return raw
    try:
        shared_dotenv = _shared_dotenv_path(ctx or get_ctx())
    except Exception:
        shared_dotenv = None
    if shared_dotenv is not None:
        try:
            env_file_vars = _parse_env_file(str(shared_dotenv))
        except Exception:
            env_file_vars = {}
        for key in ("ADAOS_TOKEN", "ADAOS_HUB_TOKEN", "HUB_TOKEN"):
            raw = str(env_file_vars.get(key) or "").strip()
            if raw:
                return raw
    try:
        conf = load_config(ctx=ctx)
    except Exception:
        conf = None
    token = str(getattr(conf, "token", "") or "").strip() if conf is not None else ""
    return token or None


def _repo_root(ctx: AgentContext, *, shared_dotenv: Path | None = None) -> Path | None:
    context_repo_root = None
    context_package_path = None
    try:
        repo_root = ctx.paths.repo_root()
        context_repo_root = repo_root() if callable(repo_root) else repo_root
    except Exception:
        try:
            package = ctx.paths.package_path()
            context_package_path = package() if callable(package) else package
        except Exception:
            context_package_path = None
    resolved = current_control_repo_root(
        shared_dotenv_path=shared_dotenv,
        context_repo_root=context_repo_root,
        context_package_path=context_package_path,
    )
    if resolved is not None:
        return resolved
    if context_repo_root is not None:
        return Path(context_repo_root).expanduser().resolve()
    if context_package_path is not None:
        try:
            return Path(context_package_path).expanduser().resolve().parents[1]
        except Exception:
            return None
    return None


def _shared_dotenv_path(ctx: AgentContext) -> Path | None:
    raw = str(os.getenv("ADAOS_SHARED_DOTENV_PATH") or "").strip()
    if raw:
        path = Path(raw).expanduser().resolve()
        return path if path.exists() else None
    repo_root = _repo_root(ctx)
    if repo_root is None:
        return None
    candidate = (repo_root / ".env").resolve()
    return candidate if candidate.exists() else None


def _slot_manifest_ready(slot: str | None) -> bool:
    if not slot:
        return False
    manifest = read_slot_manifest(slot)
    if not isinstance(manifest, dict):
        return False
    return bool(isinstance(manifest.get("argv"), list) or str(manifest.get("command") or "").strip())


def _bootstrap_core_slot(ctx: AgentContext, *, token: str | None = None) -> None:
    current = active_slot()
    if _slot_manifest_ready(current):
        return
    repo_root = _repo_root(ctx)
    if repo_root is None or not repo_root.exists():
        raise RuntimeError("cannot initialize core slot: repo root is not available")
    slot = current or "A"
    cmd = [
        str(current_control_python(repo_root)),
        "-m",
        "adaos.apps.core_update_apply",
        "--slot",
        slot,
        "--slot-dir",
        str(slot_dir(slot)),
        "--base-dir",
        str(ctx.paths.base_dir()),
        "--repo-root",
        str(repo_root),
        "--source-repo-root",
        str(repo_root),
        "--target-rev",
        str(os.getenv("ADAOS_REV") or os.getenv("ADAOS_INIT_REV") or "").strip(),
        "--target-version",
        str(BUILD_INFO.version or ""),
    ]
    if not (repo_root / ".git").exists():
        # Archive/package installs should bootstrap the slot from the local unpacked tree,
        # not from a potentially different remote branch tip.
        cmd.extend(["--repo-url", "", "--source-mode", "local-copy"])
    shared_dotenv = _shared_dotenv_path(ctx)
    if shared_dotenv is not None:
        cmd.extend(["--shared-dotenv-path", str(shared_dotenv)])
    completed = subprocess.run(cmd, capture_output=True, **_text_subprocess_kwargs())
    if completed.returncode != 0:
        raise RuntimeError(
            "failed to initialize bootstrap core slot\n"
            f"stdout:\n{(completed.stdout or '')[-4000:]}\n"
            f"stderr:\n{(completed.stderr or '')[-4000:]}"
        )
    activate_slot(slot)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_executable_text_atomically(path: Path, text: str, *, validate_bash: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(temporary.stat().st_mode | 0o111)
        if validate_bash and os.name != "nt":
            bash = shutil_which("bash")
            if bash:
                validation = _run([bash, "-n", str(temporary)])
                if validation.returncode != 0:
                    detail = str(validation.stderr or validation.stdout or "bash syntax validation failed").strip()
                    raise RuntimeError(detail)
        os.replace(temporary, path)
        try:
            flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
            directory_fd = os.open(path.parent, flags)
        except Exception:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def _sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _write_wrapper_windows(path: Path, *, argv: Sequence[str], env: Mapping[str, str]) -> None:
    def _ps_quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    # The Task Scheduler owns this persistent outer process. Every child
    # launch reads the current, atomically refreshed script in a fresh
    # process, so a managed Supervisor self-restart applies the new source
    # and environment instead of reusing the old PowerShell variables.
    lines = [
        "param([switch]$AdaosLaunchOnce)",
        "if (-not $AdaosLaunchOnce) {",
        "  $launcher = $PSCommandPath",
        "  while ($true) {",
        "    & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File $launcher -AdaosLaunchOnce",
        "    Start-Sleep -Seconds 2",
        "  }",
        "  exit",
        "}",
    ]
    for k, v in env.items():
        lines.append(f"$env:{k} = {_ps_quote(str(v))}")
    if env.get(SOURCE_MODE_ENV) == CHECKOUT_SOURCE_MODE:
        lines.append(f"Set-Location -LiteralPath {_ps_quote(str(env['ADAOS_ROOT_REPO_ROOT']))}")
    lines.append("$env:ADAOS_AUTOSTART_SELF_RESTART = '1'")
    py = str(argv[0])
    lines.append(f"$py = {_ps_quote(py)}")
    lines.append("$args = @(")
    for arg in argv[1:]:
        lines.append(f"  {_ps_quote(str(arg))}")
    lines.append(")")
    lines.append("& $py @args")
    lines.append("exit $LASTEXITCODE")
    # Windows PowerShell 5.1 needs the BOM for non-ASCII checkout paths.
    _write_executable_text_atomically(path, "\ufeff" + "\r\n".join(lines) + "\r\n")


def _write_wrapper_sh(path: Path, *, argv: Sequence[str], env: Mapping[str, str]) -> None:
    lines = ["#!/usr/bin/env bash", "set -euo pipefail"]
    shared_dotenv = str(env.get("ADAOS_SHARED_DOTENV_PATH") or "").strip()
    if shared_dotenv:
        lines.append(f"export ADAOS_SHARED_DOTENV_PATH={_sh_quote(shared_dotenv)}")
        lines.extend(
            [
                "if [ -f \"${ADAOS_SHARED_DOTENV_PATH}\" ]; then",
                "  set -a",
                "  . \"${ADAOS_SHARED_DOTENV_PATH}\"",
                "  set +a",
                "fi",
            ]
        )
    for k, v in env.items():
        lines.append(f"export {k}={_sh_quote(str(v))}")
    checkout = env.get(SOURCE_MODE_ENV) == CHECKOUT_SOURCE_MODE
    if checkout:
        lines.append(f"cd {_sh_quote(str(env['ADAOS_ROOT_REPO_ROOT']))}")
    if not checkout and "adaos.apps.supervisor" in {str(item) for item in argv}:
        fallback_argv = " ".join(_sh_quote(str(x)) for x in argv[1:])
        import_smoke = (
            "import adaos.apps.supervisor,adaos.apps.cli.app,"
            "adaos.apps.autostart_runner"
        )
        lines.extend(
            [
                f"root_python={_sh_quote(str(argv[0]))}",
                'root_repo="${ADAOS_ROOT_REPO_ROOT:-}"',
                'base_dir="${ADAOS_BASE_DIR:-$HOME/.adaos}"',
                "root_ready=0",
                'if [ -x "${root_python}" ] && [ -d "${root_repo}/src/adaos" ]; then',
                f'  if env PYTHONPATH="${{root_repo}}/src" "${{root_python}}" -c {_sh_quote(import_smoke)} >/dev/null 2>&1; then',
                "    root_ready=1",
                "  fi",
                "fi",
                'if [ "${root_ready}" != "1" ]; then',
                '  active_slot=""',
                '  previous_slot=""',
                '  if [ -f "${base_dir}/state/core_slots/active" ]; then',
                '    active_slot="$(tr -d \'[:space:]\' < "${base_dir}/state/core_slots/active" || true)"',
                "  fi",
                '  if [ -f "${base_dir}/state/core_slots/previous" ]; then',
                '    previous_slot="$(tr -d \'[:space:]\' < "${base_dir}/state/core_slots/previous" || true)"',
                "  fi",
                '  for slot in "${active_slot}" "${previous_slot}" A B; do',
                '    if [ "${slot}" != "A" ] && [ "${slot}" != "B" ]; then',
                "      continue",
                "    fi",
                '    slot_repo="${base_dir}/state/core_slots/slots/${slot}/repo"',
                '    slot_python="${base_dir}/state/core_slots/slots/${slot}/venv/bin/python"',
                '    if [ ! -x "${slot_python}" ]; then',
                '      slot_python="${base_dir}/state/core_slots/slots/${slot}/venv/bin/python3"',
                "    fi",
                '    if [ ! -x "${slot_python}" ] || [ ! -d "${slot_repo}/src/adaos" ]; then',
                "      continue",
                "    fi",
                f'    if ! env PYTHONPATH="${{slot_repo}}/src" "${{slot_python}}" -c {_sh_quote(import_smoke)} >/dev/null 2>&1; then',
                "      continue",
                "    fi",
                '    recovery_dir="${base_dir}/state/root_recovery"',
                '    mkdir -p "${recovery_dir}"',
                '    recovery_tmp="${recovery_dir}/latest.$$"',
                "    {",
                "      printf 'state=slot_fallback\\n'",
                "      printf 'reason=root_import_preflight_failed\\n'",
                "      printf 'slot=%s\\n' \"${slot}\"",
                "      printf 'root_repo=%s\\n' \"${root_repo}\"",
                "      printf 'slot_repo=%s\\n' \"${slot_repo}\"",
                "      printf 'started_at=%s\\n' \"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"",
                '    } > "${recovery_tmp}"',
                '    mv -f "${recovery_tmp}" "${recovery_dir}/latest.env"',
                '    export ADAOS_ROOT_RECOVERY_FALLBACK=1',
                '    export ADAOS_ROOT_RECOVERY_SLOT="${slot}"',
                '    exec env PYTHONPATH="${slot_repo}/src" "${slot_python}" ' + fallback_argv,
                "  done",
                "fi",
            ]
        )
    lines.extend(
        [
            "max_nofile=$(ulimit -H -n 2>/dev/null || true)",
            "if [ -n \"${max_nofile}\" ] && [ \"${max_nofile}\" != \"unlimited\" ]; then",
            "  ulimit -n \"${max_nofile}\" 2>/dev/null || true",
            "fi",
        ]
    )
    quoted = " ".join(_sh_quote(str(x)) for x in argv)
    if not checkout and "adaos.apps.supervisor" in {str(item) for item in argv}:
        lines.append('exec env PYTHONPATH="${root_repo}/src" ' + quoted)
    else:
        lines.append(f"exec {quoted}")
    _write_executable_text_atomically(path, "\n".join(lines) + "\n", validate_bash=True)


def _linux_cli_shim_path() -> Path:
    raw = str(os.getenv("ADAOS_LINUX_CLI_SHIM_PATH") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    if os.getenv("ADAOS_TESTING") == "1":
        return (_home() / "bin" / "adaos").resolve()
    return Path("/usr/local/bin/adaos").resolve()


def _linux_cli_shim_is_owned(path: Path) -> bool:
    if not path.exists() and not path.is_symlink():
        return True
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False
    owned_markers = (
        _LINUX_CLI_SHIM_MARKER,
        "adaos.apps.cli.app",
        ".venv/bin/adaos",
        ".venv\\Scripts\\adaos",
    )
    return any(marker in text for marker in owned_markers)


def _write_linux_cli_shim(path: Path, spec: AutostartSpec) -> None:
    python = str(spec.argv[0])
    lines = [
        "#!/usr/bin/env sh",
        f"# {_LINUX_CLI_SHIM_MARKER}. Safe to overwrite.",
        "set -eu",
    ]
    for key, value in spec.env.items():
        if key not in _LINUX_CLI_SHIM_ENV_KEYS:
            continue
        if key == "PYTHONPATH":
            continue
        lines.append(f"export {key}={_sh_quote(str(value))}")
    lines.extend(
        [
            'BASE_DIR="${ADAOS_BASE_DIR:-$HOME/.adaos}"',
            'ACTIVE_FILE="$BASE_DIR/state/core_slots/active"',
            'ACTIVE_SLOT=""',
            'if [ -f "$ACTIVE_FILE" ]; then',
            '  ACTIVE_SLOT="$(tr -d \'[:space:]\' < "$ACTIVE_FILE")"',
            "fi",
            'if [ "$ACTIVE_SLOT" = "A" ] || [ "$ACTIVE_SLOT" = "B" ]; then',
            '  SLOT_DIR="$BASE_DIR/state/core_slots/slots/$ACTIVE_SLOT"',
            '  REPO_DIR="$SLOT_DIR/repo"',
            '  VENV_DIR="$SLOT_DIR/venv"',
            '  if [ -x "$VENV_DIR/bin/python" ] && [ -f "$REPO_DIR/src/adaos/apps/autostart_runner.py" ]; then',
            '    export ADAOS_ACTIVE_CORE_SLOT="$ACTIVE_SLOT"',
            '    export ADAOS_ACTIVE_CORE_SLOT_DIR="$SLOT_DIR"',
            '    export ADAOS_SLOT_REPO_ROOT="$REPO_DIR"',
            '    if [ -d "$REPO_DIR/src" ]; then',
            '      export PYTHONPATH="$REPO_DIR/src"',
            "    fi",
            '    exec "$VENV_DIR/bin/python" -m adaos.apps.cli.app "$@"',
            "  fi",
            "fi",
        ]
    )
    if "PYTHONPATH" in spec.env:
        lines.append(f"export PYTHONPATH={_sh_quote(str(spec.env['PYTHONPATH']))}")
    lines.append(f"exec {_sh_quote(python)} -m adaos.apps.cli.app \"$@\"")
    _write_executable_text_atomically(path, "\n".join(lines) + "\n", validate_bash=True)


def _linux_cli_shim_status(*, base_dir: Path | str | None = None) -> dict[str, object]:
    path = _linux_cli_shim_path()
    payload: dict[str, object] = {
        "path": str(path),
        "exists": bool(path.exists() or path.is_symlink()),
    }
    if not payload["exists"]:
        payload["managed"] = False
        return payload
    payload["managed"] = _linux_cli_shim_is_owned(path)
    env = _parse_wrapper_env(path)
    for key in ("ADAOS_BASE_DIR", "ADAOS_PROFILE", "ADAOS_ROOT_REPO_ROOT", "PYTHONPATH"):
        value = str(env.get(key) or "").strip()
        if value:
            payload[key.lower()] = value
    payload.update(_wrapper_control_plane_payload(path, base_dir=env.get("ADAOS_BASE_DIR") or base_dir))
    return payload


def _install_linux_cli_shim(spec: AutostartSpec) -> dict[str, object]:
    path = _linux_cli_shim_path()
    if not _is_linux():
        return {"ok": False, "path": str(path), "skipped": True, "reason": "not_linux"}
    if not _linux_is_root():
        return {"ok": False, "path": str(path), "skipped": True, "reason": "requires_root"}
    if not _linux_cli_shim_is_owned(path):
        return {
            "ok": False,
            "path": str(path),
            "skipped": True,
            "reason": "existing_non_adaos_file",
        }
    try:
        _write_linux_cli_shim(path, spec)
    except Exception as exc:
        return {"ok": False, "path": str(path), "error": str(exc)}
    payload = {"ok": True}
    payload.update(_linux_cli_shim_status(base_dir=spec.env.get("ADAOS_BASE_DIR")))
    return payload


def _text_subprocess_kwargs() -> dict[str, object]:
    # Child tools on Windows often emit UTF-8 regardless of the active console code page.
    # Decode defensively so autostart status/enable commands never fail in reader threads.
    return {"text": True, "encoding": "utf-8", "errors": "replace"}


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if _is_windows() else 0
    return subprocess.run(cmd, capture_output=True, creationflags=flags, **_text_subprocess_kwargs())


_WINDOWS_RECOVERY_TRIGGER_ID = "AdaOSSupervisorRecovery"
_WINDOWS_RECOVERY_INTERVAL = "PT1M"


def _windows_recovery_trigger_script() -> str:
    # Restart-on-failure is not sufficient when Task Scheduler classifies the
    # interrupted wrapper as manually stopped. One repeat trigger on the same
    # task covers that case too; IgnoreNew prevents a second live Supervisor.
    # The Supervisor, not the launcher, owns the persisted operator-stop hold.
    return (
        "$recovery = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        "-RepetitionInterval (New-TimeSpan -Minutes 1); "
        f"$recovery.Id = '{_WINDOWS_RECOVERY_TRIGGER_ID}'; "
        "$recovery.Repetition.StopAtDurationEnd = $false; "
    )


def _windows_legacy_task_arguments(wrapper: Path) -> str:
    return f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{wrapper}"'


def _windows_task_action(wrapper: Path) -> tuple[str, str]:
    # Bind the task to the base interpreter, so updating a Core slot does not
    # remove the task's launcher. The wrapper still selects each Core launch.
    pythonw = Path(getattr(sys, "_base_executable", sys.executable)).with_name("pythonw.exe")
    if not _is_windows() or not pythonw.is_file():
        return "powershell.exe", _windows_legacy_task_arguments(wrapper)

    launcher = wrapper.with_suffix(".pyw")
    source = '''\
import os
from pathlib import Path
import subprocess
import time

wrapper = Path(__file__).with_suffix('.ps1')
powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
while True:
    subprocess.run(
        [str(powershell), '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
         '-File', str(wrapper), '-AdaosLaunchOnce'],
        stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    time.sleep(2)
'''
    if not launcher.is_file() or launcher.read_text(encoding="utf-8") != source:
        _write_executable_text_atomically(launcher, source)
    return str(pythonw), f'-I -S "{launcher}"'


def _register_windows_task(
    task_name: str, *, wrapper: Path, working_directory: Path, force: bool,
) -> dict[str, object]:
    """Register one interactive, least-privilege task with its reliability policy.

    The Task Scheduler registration API supports a current-user logon task
    without requiring the administrator-only schtasks /Create path.
    """
    def quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    task_name_literal = quote(str(task_name))
    executable, arguments = _windows_task_action(wrapper)
    directory_literal = quote(str(working_directory))
    replace = " -Force" if force else ""
    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name; "
        f"$action = New-ScheduledTaskAction -Execute {quote(executable)} "
        f"-Argument {quote(arguments)} -WorkingDirectory {directory_literal}; "
        "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user; "
        f"{_windows_recovery_trigger_script()}"
        "$principal = New-ScheduledTaskPrincipal -UserId $user "
        "-LogonType Interactive -RunLevel Limited; "
        "$settings = New-ScheduledTaskSettingsSet "
        f"-Priority {WINDOWS_TASK_PRIORITY} "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -DontStopOnIdleEnd "
        "-StartWhenAvailable "
        "-MultipleInstances IgnoreNew "
        "-ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 "
        "-RestartInterval (New-TimeSpan -Minutes 1); "
        f"Register-ScheduledTask -TaskName {task_name_literal} -TaskPath '\\' "
        "-Action $action -Trigger @($trigger,$recovery) -Principal $principal -Settings $settings "
        f"-Description 'AdaOS Supervisor for the current user'{replace} | Out-Null"
    )
    proc = _run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            script,
        ]
    )
    if proc.returncode != 0:
        raise RuntimeError(
            (
                proc.stderr
                or proc.stdout
                or "failed to register the current-user AdaOS scheduled task"
            ).strip()
        )
    return {
        "allow_start_on_batteries": True,
        "stop_on_batteries": False,
        "stop_on_idle_end": False,
        "start_when_available": True,
        "execution_time_limit": "PT0S",
        "restart_count": 999,
        "restart_interval": "PT1M",
        "recovery_trigger_interval": _WINDOWS_RECOVERY_INTERVAL,
        "logon_type": "interactive_current_user",
        "run_level": "limited",
        "priority": WINDOWS_TASK_PRIORITY,
        "multiple_instances": "IgnoreNew",
        "enabled": True,
    }


def _ensure_windows_task_reliability(task_name: str, *, wrapper: Path) -> dict[str, object]:
    """Repair only our exact enabled wrapper, without a stop/start.

    Keep any other triggers and leave disabled tasks disabled. The dedicated
    trigger ID makes repeated refreshes idempotent.
    """
    def quote(value: str) -> str:
        return "'" + value.replace("'", "''") + "'"

    name = quote(str(task_name))
    expected_legacy = quote(_windows_legacy_task_arguments(wrapper))
    launcher = wrapper.with_suffix(".pyw")
    expected_windowless = quote(f'-I -S "{launcher}"')
    executable, arguments = _windows_task_action(wrapper)
    expected_executable, expected_arguments = quote(executable), quote(arguments)
    upgrade_action = ""
    if executable != "powershell.exe":
        upgrade_action = (
            f"if ($t.Actions[0].Execute -ne {expected_executable} -or $t.Actions[0].Arguments -cne {expected_arguments}) {{ "
            f"$changes.Action = New-ScheduledTaskAction -Execute {expected_executable} "
            f"-Argument {expected_arguments} -WorkingDirectory $t.Actions[0].WorkingDirectory }}; "
        )
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$t = Get-ScheduledTask -TaskName {name} -TaskPath '\\' -ErrorAction SilentlyContinue; "
        "if (-not $t) { 'not_registered'; exit }; "
        "if ($t.Actions.Count -ne 1) { 'not_owned'; exit }; "
        f"$legacy = $t.Actions[0].Execute -eq 'powershell.exe' -and $t.Actions[0].Arguments -ceq {expected_legacy}; "
        "$windowless = (Split-Path -Leaf $t.Actions[0].Execute) -eq 'pythonw.exe' "
        f"-and $t.Actions[0].Arguments -ceq {expected_windowless}; "
        "if (-not ($legacy -or $windowless)) { 'not_owned'; exit }; "
        "if (-not $t.Settings.Enabled) { 'disabled'; exit }; "
        "$changes = @{}; "
        f"{upgrade_action}"
        f"if ($t.Settings.Priority -ne {WINDOWS_TASK_PRIORITY}) {{ "
        f"$t.Settings.Priority = {WINDOWS_TASK_PRIORITY}; $changes.Settings = $t.Settings }}; "
        "if ($t.Settings.MultipleInstances.ToString() -ne 'IgnoreNew') { "
        "$t.Settings.MultipleInstances = 'IgnoreNew'; $changes.Settings = $t.Settings }; "
        f"$owned = @($t.Triggers | Where-Object {{ $_.Id -eq '{_WINDOWS_RECOVERY_TRIGGER_ID}' }}); "
        "if ($owned.Count -ne 1 -or $owned[0].CimClass.CimClassName -ne 'MSFT_TaskTimeTrigger' "
        f"-or -not $owned[0].Enabled -or $owned[0].Repetition.Interval -ne '{_WINDOWS_RECOVERY_INTERVAL}' "
        "-or $owned[0].Repetition.Duration -or $owned[0].Repetition.StopAtDurationEnd) { "
        f"{_windows_recovery_trigger_script()}"
        f"$changes.Trigger = @($t.Triggers | Where-Object {{ $_.Id -ne '{_WINDOWS_RECOVERY_TRIGGER_ID}' }}) + @($recovery) }}; "
        "if ($changes.Count -eq 0) { 'unchanged'; exit }; "
        f"Set-ScheduledTask -TaskName {name} -TaskPath '\\' @changes | Out-Null; "
        "'updated'"
    )
    proc = _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script])
    state = str(proc.stdout or "").strip()
    return {
        "ok": proc.returncode == 0 and state in {"updated", "unchanged", "not_registered", "disabled"},
        "changed": proc.returncode == 0 and state == "updated",
        "state": state if proc.returncode == 0 and state in {
            "updated", "unchanged", "not_registered", "not_owned", "disabled",
        } else "error",
        "expected_priority": WINDOWS_TASK_PRIORITY,
        "expected_recovery_trigger_interval": _WINDOWS_RECOVERY_INTERVAL,
    }


def _safe_proc_cmdline(proc: psutil.Process) -> list[str]:
    try:
        return [str(part) for part in proc.cmdline()]
    except Exception:
        return []


def _safe_proc_environ(proc: psutil.Process) -> dict[str, str]:
    try:
        raw = proc.environ()
    except Exception:
        return {}
    return {str(k): str(v) for k, v in raw.items()}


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


def _same_path_text(raw: str, expected: Path) -> bool:
    value = str(raw or "").strip().strip('"').strip("'")
    if not value:
        return False
    try:
        return Path(value).expanduser().resolve() == expected.expanduser().resolve()
    except Exception:
        try:
            return os.path.normcase(os.path.abspath(value)) == os.path.normcase(os.path.abspath(str(expected)))
        except Exception:
            return False


def _cmdline_references_path(cmdline: Sequence[str], path: Path) -> bool:
    try:
        expected = path.expanduser().resolve()
    except Exception:
        expected = path
    expected_text = os.path.normcase(str(expected))
    expected_slash = expected_text.replace("\\", "/")
    for part in cmdline:
        raw = str(part or "").strip()
        if _same_path_text(raw, expected):
            return True
        normalized = os.path.normcase(raw.strip('"').strip("'"))
        if expected_text and expected_text in normalized:
            return True
        normalized_slash = normalized.replace("\\", "/")
        if expected_slash and expected_slash in normalized_slash:
            return True
    return False


def _env_base_dir_matches(env: Mapping[str, str], base_dir: Path) -> bool:
    raw = str(env.get("ADAOS_BASE_DIR") or "").strip()
    if not raw:
        return False
    try:
        return Path(raw).expanduser().resolve() == base_dir.expanduser().resolve()
    except Exception:
        return os.path.normcase(os.path.abspath(raw)) == os.path.normcase(os.path.abspath(str(base_dir)))


def _autostart_process_match_reason(proc: psutil.Process, *, base_dir: Path, wrapper: Path) -> str | None:
    cmdline = _safe_proc_cmdline(proc)
    if _cmdline_references_path(cmdline, wrapper):
        return "wrapper"
    if _is_windows() and any(
        _cmdline_references_path(cmdline, path)
        for path in (_windows_wrapper_path(base_dir), _legacy_windows_wrapper_path(base_dir))
        if path != wrapper
    ):
        return "wrapper"
    if _is_windows() and cmdline and Path(cmdline[0]).name.lower() == "pythonw.exe" and any(
        _cmdline_references_path(cmdline, path.with_suffix(".pyw"))
        for path in (wrapper, _windows_wrapper_path(base_dir), _legacy_windows_wrapper_path(base_dir))
    ):
        return "wrapper"
    joined = " ".join(part.lower() for part in cmdline)
    python_sidecar = any(
        cmdline[index] == "-m" and cmdline[index + 1] == "adaos.services.realtime_sidecar"
        for index in range(max(0, len(cmdline) - 1))
    )
    go_sidecar = (
        len(cmdline) >= 2
        and Path(cmdline[0]).name.lower() in {"adaosd", "adaosd.exe"}
        and cmdline[1] == "realtime-sidecar"
    )
    sidecar = python_sidecar or go_sidecar
    if "adaos.apps.supervisor" not in joined and "adaos.apps.autostart_runner" not in joined and not sidecar:
        return None
    env = _safe_proc_environ(proc)
    if str(env.get("ADAOS_AUTOSTART_MANAGED") or "").strip() != "1":
        return None
    if not _env_base_dir_matches(env, base_dir):
        return None
    if sidecar:
        # A task/wrapper may already have exited. Its managed sidecar still
        # belongs to this installation and can retain log/database handles.
        return "realtime_sidecar" if str(env.get("ADAOS_REALTIME_CHILD") or "").strip() == "1" else None
    if "adaos.apps.supervisor" in joined:
        return "supervisor"
    return "autostart_runner"


def _has_matched_parent(proc: psutil.Process, matched_pids: set[int]) -> bool:
    try:
        parent = proc.parent()
    except psutil.Error:
        return False
    while parent is not None:
        try:
            pid = int(getattr(parent, "pid", 0) or 0)
        except Exception:
            return False
        if pid in matched_pids:
            return True
        try:
            parent = parent.parent()
        except psutil.Error:
            return False
    return False


def _find_live_autostart_worker_roots(*, base_dir: Path, wrapper: Path) -> list[dict[str, object]]:
    protected_pids = _current_process_family_pids()
    matches: list[tuple[psutil.Process, str]] = []
    try:
        processes = list(psutil.process_iter(["pid", "cmdline"]))
    except Exception:
        processes = []
    for proc in processes:
        try:
            pid = int(getattr(proc, "pid", 0) or 0)
        except Exception:
            continue
        if pid <= 0 or pid in protected_pids:
            continue
        reason = _autostart_process_match_reason(proc, base_dir=base_dir, wrapper=wrapper)
        if reason:
            matches.append((proc, reason))
    matched_pids = {int(getattr(proc, "pid", 0) or 0) for proc, _ in matches}
    roots: list[dict[str, object]] = []
    for proc, reason in matches:
        pid = int(getattr(proc, "pid", 0) or 0)
        if pid <= 0 or _has_matched_parent(proc, matched_pids):
            continue
        roots.append({"pid": pid, "kind": reason, "cmdline": _safe_proc_cmdline(proc)})
    roots.sort(key=lambda item: (0 if item.get("kind") == "wrapper" else 1, int(item.get("pid") or 0)))
    return roots


def _terminate_process_tree(pid: int) -> dict[str, object]:
    if pid <= 0 or pid == os.getpid():
        return {"pid": pid, "ok": False, "reason": "protected_pid"}
    if _is_windows():
        proc = _run(["taskkill", "/PID", str(int(pid)), "/T", "/F"])
        ok = proc.returncode == 0
        payload: dict[str, object] = {"pid": pid, "ok": ok, "returncode": proc.returncode}
        output = (proc.stderr or proc.stdout or "").strip()
        if output:
            payload["message"] = output
        return payload
    try:
        proc = psutil.Process(pid)
    except psutil.Error:
        return {"pid": pid, "ok": True, "reason": "already_exited"}
    try:
        children = proc.children(recursive=True)
    except psutil.Error:
        children = []
    for child in reversed(children):
        try:
            child.terminate()
        except psutil.Error:
            pass
    psutil.wait_procs(children, timeout=3.0)
    for child in children:
        try:
            if child.is_running():
                child.kill()
        except psutil.Error:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=5.0)
        return {"pid": pid, "ok": True}
    except psutil.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=3.0)
            return {"pid": pid, "ok": True, "forced": True}
        except psutil.Error as exc:
            return {"pid": pid, "ok": False, "error": str(exc)}
    except psutil.Error as exc:
        return {"pid": pid, "ok": False, "error": str(exc)}


def _stop_live_autostart_worker(*, base_dir: Path, wrapper: Path) -> dict[str, object]:
    roots = _find_live_autostart_worker_roots(base_dir=base_dir, wrapper=wrapper)
    if not roots:
        return {"status": "not_found", "pids": []}
    stopped: list[int] = []
    failed: list[dict[str, object]] = []
    for root in roots:
        pid = int(root.get("pid") or 0)
        result = _terminate_process_tree(pid)
        if result.get("ok"):
            stopped.append(pid)
        else:
            failed.append(result)
    status = "stopped"
    if failed and stopped:
        status = "partial"
    elif failed:
        status = "failed"
    return {
        "status": status,
        "pids": [int(root.get("pid") or 0) for root in roots],
        "roots": roots,
        "stopped_pids": stopped,
        "failed": failed,
    }


def _is_local_url(url: str | None) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        host = str(urlparse(raw).hostname or "").strip().lower()
    except Exception:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def _state_dir() -> Path:
    return current_state_dir()


def _tcp_probe(host: str, port: int, *, timeout: float = 0.6) -> bool:
    host = str(host or "").strip() or DEFAULT_LOOPBACK_HOST
    try:
        port_i = int(port)
    except Exception:
        return False
    try:
        with socket.create_connection((host, port_i), timeout=timeout):
            return True
    except Exception:
        return False


def _local_url_to_host_port(url: str | None) -> tuple[str, int] | None:
    raw = str(url or "").strip()
    if not raw or not _is_local_url(raw):
        return None
    try:
        parsed = urlparse(raw)
        host = str(parsed.hostname or "").strip() or DEFAULT_LOOPBACK_HOST
        port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
    except Exception:
        return None
    return host, port


def _pidfile_control_candidates() -> list[tuple[float, str, int]]:
    found: list[tuple[float, str, int]] = []
    try:
        api_dir = _state_dir() / "api"
        if not api_dir.exists():
            return found
        for path in api_dir.glob("serve-*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            try:
                pid = int(data.get("pid") or 0)
                proc = psutil.Process(pid)
                cmdline = " ".join(str(part) for part in proc.cmdline()).lower()
                live_owner = (
                    pid > 0
                    and proc.is_running()
                    and proc.status() != psutil.STATUS_ZOMBIE
                    and "adaos" in cmdline
                    and any(token in cmdline for token in (" serve", "autostart_runner", "apps.supervisor"))
                )
            except (ValueError, TypeError, psutil.Error):
                live_owner = False
            if not live_owner:
                continue
            advertised = _local_url_to_host_port(data.get("advertised_base"))
            if advertised is None:
                continue
            try:
                started_at = float(data.get("started_at") or 0.0)
            except Exception:
                started_at = 0.0
            found.append((started_at, advertised[0], advertised[1]))
    except Exception:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def _core_update_status_from_base_dir(base_dir: Path | str | None) -> dict[str, object] | None:
    try:
        if base_dir:
            status_path = (Path(base_dir).expanduser().resolve() / "state" / "core_update" / "status.json").resolve()
            if not status_path.exists():
                return None
            payload = json.loads(status_path.read_text(encoding="utf-8"))
            return payload if isinstance(payload, dict) else None
    except Exception:
        return None
    return None


def _http_probe_local_control(host: str, port: int, *, timeout: float = 0.5) -> bool:
    base = f"http://{str(host or DEFAULT_LOOPBACK_HOST).strip() or DEFAULT_LOOPBACK_HOST}:{int(port)}"
    sess = requests.Session()
    try:
        sess.trust_env = False
    except Exception:
        pass
    try:
        resp = sess.get(f"{base}/api/ping", headers={"Accept": "application/json"}, timeout=timeout)
        if int(resp.status_code) == 200:
            try:
                payload = resp.json()
            except Exception:
                payload = None
            runtime = payload.get("runtime") if isinstance(payload, dict) else {}
            transition_role = str((runtime or {}).get("transition_role") or "").strip().lower()
            if transition_role == "candidate":
                return False
            if isinstance(runtime, dict) and runtime.get("admin_mutation_allowed") is False:
                return False
            return True
    except Exception:
        pass
    token = _default_control_token()
    headers = {"Accept": "application/json"}
    if token:
        headers["X-AdaOS-Token"] = token
    try:
        resp = sess.get(f"{base}/api/node/status", headers=headers, timeout=timeout)
        return int(resp.status_code) in {200, 401, 403}
    except Exception:
        return False


def _discover_live_control_bind(configured_host: str, configured_port: int) -> tuple[str, int] | None:
    candidates: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    def _push(host: str | None, port: int | None) -> None:
        try:
            host_norm = str(host or "").strip() or DEFAULT_LOOPBACK_HOST
            port_norm = int(port or 0)
        except Exception:
            return
        if port_norm <= 0:
            return
        item = (host_norm, port_norm)
        if item in seen:
            return
        seen.add(item)
        candidates.append(item)

    _push(configured_host, configured_port)
    try:
        conf = load_config()
    except Exception:
        conf = None
    if conf is not None:
        try:
            local_bind = _local_url_to_host_port(getattr(conf, "hub_url", None))
        except Exception:
            local_bind = None
        if local_bind is not None:
            _push(*local_bind)
    for _, host, port in _pidfile_control_candidates():
        _push(host, port)
    for raw in runtime_fallback_http_bases(include_localhost=True, order="host"):
        parsed = urlparse(raw)
        _push(parsed.hostname, parsed.port)

    for host, port in candidates:
        if _http_probe_local_control(host, port):
            return host, port
    for host, port in candidates:
        if (host, port) == (configured_host, configured_port) and _tcp_probe(host, port):
            return host, port
    return None


def _host_matches_listener(bind_host: str, listener_host: str | None) -> bool:
    host = str(bind_host or "").strip().lower()
    other = str(listener_host or "").strip().lower()
    if not host or host in {"0.0.0.0", "::", "[::]"}:
        return True
    if host == other:
        return True
    loopbacks = {"127.0.0.1", "::1", "localhost"}
    wildcard = {"0.0.0.0", "::", "[::]"}
    return host in loopbacks and (other in loopbacks or other in wildcard)


def _find_listening_pid(host: str, port: int) -> int | None:
    try:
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
    return None


def _process_kind_from_cmdline(cmdline: Sequence[str]) -> str:
    joined = " ".join(str(part or "").lower() for part in cmdline)
    if "adaos.apps.supervisor" in joined:
        return "supervisor"
    if "adaos.apps.autostart_runner" in joined:
        return "autostart_runner"
    if "adaos" in joined and "api" in joined and "serve" in joined:
        return "api_server"
    if "python" in joined:
        return "python"
    return "process"


def _process_summary(pid: int) -> dict[str, object] | None:
    try:
        proc = psutil.Process(pid)
        cmdline = [str(part) for part in proc.cmdline()]
    except Exception:
        return None
    kind = _process_kind_from_cmdline(cmdline)
    return {
        "pid": pid,
        "process_kind": kind,
        "cmdline": cmdline,
        "cmdline_text": " ".join(cmdline),
    }


def _probe_supervisor_status(supervisor_url: str, token: str | None) -> dict[str, object] | None:
    base = str(supervisor_url or "").strip().rstrip("/")
    if not base:
        return None
    parsed = urlparse(base)
    if parsed.hostname and parsed.port and not _tcp_probe(parsed.hostname, int(parsed.port), timeout=0.15):
        return None
    headers = {"Accept": "application/json"}
    if token:
        headers["X-AdaOS-Token"] = str(token)
    try:
        response = requests.get(f"{base}/api/supervisor/status", headers=headers, timeout=(0.3, 1.2))
        if int(response.status_code) != 200:
            return None
        payload = response.json()
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _server_owner_from_listener(host: str, port: int) -> dict[str, object] | None:
    pid = _find_listening_pid(host, port)
    if not pid:
        return None
    summary = _process_summary(pid)
    if not summary:
        return None
    process_kind = str(summary.get("process_kind") or "process")
    owner_kind = "autostart" if process_kind in {"supervisor", "autostart_runner"} else "api"
    if process_kind not in {"supervisor", "autostart_runner", "api_server"}:
        owner_kind = "unknown"
    return {
        "kind": owner_kind,
        "process_kind": process_kind,
        "pid": pid,
        "url": f"http://{host}:{int(port)}",
        "source": "listener",
    }


def _server_owner_payload(payload: Mapping[str, object]) -> dict[str, object] | None:
    try:
        host = str(payload.get("host") or "127.0.0.1")
        port = int(payload.get("port") or 0)
    except Exception:
        return None
    if port <= 0:
        return None

    wrapper_env = payload.get("wrapper_env") if isinstance(payload.get("wrapper_env"), Mapping) else {}
    token = str((wrapper_env or {}).get("ADAOS_TOKEN") or "").strip() or _default_control_token()
    supervisor_url = str(payload.get("supervisor_url") or "").strip().rstrip("/")
    supervisor_status = _probe_supervisor_status(supervisor_url, token) if supervisor_url else None
    if isinstance(supervisor_status, dict) and supervisor_status.get("ok") is True:
        try:
            runtime_pid = int(supervisor_status.get("managed_pid") or 0) or None
        except Exception:
            runtime_pid = None
        try:
            supervisor_pid = int(supervisor_status.get("supervisor_pid") or 0) or None
        except Exception:
            supervisor_pid = None
        owner: dict[str, object] = {
            "kind": "autostart",
            "process_kind": "autostart_runner",
            "pid": runtime_pid,
            "url": supervisor_status.get("runtime_url") or f"http://{host}:{int(port)}",
            "control_kind": "supervisor",
            "control_pid": supervisor_pid,
            "control_url": supervisor_url,
            "source": "supervisor",
        }
        for key in ("active_slot", "runtime_state", "transition_role", "managed_start_reason"):
            value = supervisor_status.get(key)
            if value not in (None, ""):
                owner[key] = value
        if payload.get("scope"):
            owner["service_scope"] = payload.get("scope")
        return owner

    listener_owner = _server_owner_from_listener(host, port)
    if listener_owner:
        if payload.get("scope"):
            listener_owner["service_scope"] = payload.get("scope")
        return listener_owner
    if payload.get("active") is True:
        owner = {
            "kind": "autostart",
            "process_kind": "service",
            "url": f"http://{host}:{int(port)}",
            "source": "service",
        }
        if payload.get("service_main_pid"):
            owner["control_pid"] = payload.get("service_main_pid")
        if payload.get("scope"):
            owner["service_scope"] = payload.get("scope")
        if supervisor_url:
            owner["control_kind"] = "supervisor"
            owner["control_url"] = supervisor_url
        return owner
    return None


def _attach_server_owner(payload: dict[str, object]) -> None:
    owner = _server_owner_payload(payload)
    if not owner:
        return
    payload["server_owner"] = owner
    payload["server_owner_kind"] = owner.get("kind")


def _linux_service_main_pid(scope: str) -> int | None:
    if not shutil_which("systemctl"):
        return None
    cmd = ["systemctl", "show", "-p", "MainPID", "--value", _linux_service_name()]
    if str(scope or "").strip().lower() == "user":
        if not _linux_systemctl_user_available():
            return None
        cmd = ["systemctl", "--user", "show", "-p", "MainPID", "--value", _linux_service_name()]
    elif not (_linux_is_root() and _linux_has_systemd_pid1()):
        return None
    try:
        proc = _run(cmd)
        if proc.returncode != 0:
            return None
        value = int(str(proc.stdout or "").strip() or "0")
    except Exception:
        return None
    return value if value > 0 else None


def _linux_systemctl_cmd(scope: str, *args: str) -> list[str]:
    cmd = ["systemctl"]
    if str(scope or "").strip().lower() == "user":
        cmd.append("--user")
    cmd.extend(args)
    return cmd


def _linux_restart_wait_timeout(scope: str, service_name: str) -> float:
    """
    Give `systemctl restart --no-block` enough time to finish the stop/start cycle.

    The service can legitimately remain in `deactivating` for close to systemd's
    stop timeout before the new process is spawned. Our CLI should not time out
    earlier than the service manager itself.
    """
    fallback_timeout = 120.0
    cmd = _linux_systemctl_cmd(
        scope,
        "show",
        service_name,
        "-p",
        "TimeoutStopUSec",
        "-p",
        "TimeoutStartUSec",
        "-p",
        "RestartUSec",
        "--value",
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=5, **_text_subprocess_kwargs())
        if proc.returncode != 0:
            return fallback_timeout
        values = [line.strip() for line in str(proc.stdout or "").splitlines()]
        parsed: list[float] = []
        for raw in values[:3]:
            if not raw:
                continue
            try:
                micros = int(raw)
            except Exception:
                continue
            if micros <= 0:
                continue
            parsed.append(micros / 1_000_000.0)
        if not parsed:
            return fallback_timeout
        stop_timeout = parsed[0] if len(parsed) >= 1 else 0.0
        start_timeout = parsed[1] if len(parsed) >= 2 else 0.0
        restart_delay = parsed[2] if len(parsed) >= 3 else 0.0
        # Keep some headroom for PID / probe convergence without waiting forever.
        return max(fallback_timeout, stop_timeout + start_timeout + restart_delay + 15.0)
    except Exception:
        return fallback_timeout


def _linux_wait_for_restart_ready(
    *,
    scope: str,
    service_name: str,
    configured_host: str | None,
    configured_port: int | None,
    previous_main_pid: int | None,
    timeout: float | None = None,
    poll_interval: float = 0.5,
) -> dict[str, object]:
    effective_timeout = _linux_restart_wait_timeout(scope, service_name) if timeout is None else timeout
    deadline = time.monotonic() + max(effective_timeout, 1.0)
    last_active = ""
    last_pid: int | None = None
    last_listening = False

    while time.monotonic() < deadline:
        active_proc = _run(_linux_systemctl_cmd(scope, "is-active", service_name))
        last_active = str(active_proc.stdout or active_proc.stderr or "").strip()
        last_pid = _linux_service_main_pid(scope)

        live_host_port = None
        if configured_host and configured_port:
            live_host_port = _discover_live_control_bind(configured_host, configured_port)
            last_listening = live_host_port is not None
        else:
            last_listening = active_proc.returncode == 0

        active_ok = active_proc.returncode == 0
        pid_ok = last_pid is not None and (previous_main_pid is None or last_pid != previous_main_pid)
        listening_ok = last_listening if configured_host and configured_port else True
        if active_ok and pid_ok and listening_ok:
            payload: dict[str, object] = {
                "active": True,
                "listening": bool(last_listening),
                "service_main_pid": last_pid,
            }
            if live_host_port is not None:
                payload["host"] = live_host_port[0]
                payload["port"] = live_host_port[1]
                payload["url"] = f"http://{live_host_port[0]}:{int(live_host_port[1])}"
            elif configured_host and configured_port:
                payload["host"] = configured_host
                payload["port"] = int(configured_port)
                payload["url"] = f"http://{configured_host}:{int(configured_port)}"
            return payload
        time.sleep(max(poll_interval, 0.05))

    status_proc = _run(_linux_systemctl_cmd(scope, "status", service_name, "--no-pager", "--lines=40"))
    raise RuntimeError(
        f"timed out waiting for {service_name} to restart\n"
        f"active: {last_active or 'unknown'}\n"
        f"main pid: {last_pid or 'unknown'}\n"
        f"listening: {last_listening}\n"
        f"stdout:\n{(status_proc.stdout or '')[-4000:]}\n"
        f"stderr:\n{(status_proc.stderr or '')[-4000:]}"
    )


def _windows_wait_for_restart_ready(
    *,
    task_name: str,
    base_dir: Path,
    wrapper: Path,
    configured_host: str,
    configured_port: int,
    supervisor_host: str | None,
    supervisor_port: int | None,
    previous_supervisor_pid: int | None,
    timeout: float = 120.0,
    poll_interval: float = 0.5,
) -> dict[str, object]:
    deadline = time.monotonic() + max(timeout, 1.0)
    last_root_pids: list[int] = []
    last_supervisor_pid: int | None = None
    last_listening = False
    last_supervisor_listening = False

    while time.monotonic() < deadline:
        roots = _find_live_autostart_worker_roots(base_dir=base_dir, wrapper=wrapper)
        last_root_pids = sorted(int(item.get("pid") or 0) for item in roots if int(item.get("pid") or 0) > 0)
        live_host_port = _discover_live_control_bind(configured_host, configured_port)
        last_listening = live_host_port is not None
        if supervisor_host and supervisor_port:
            last_supervisor_listening = _tcp_probe(supervisor_host, supervisor_port, timeout=0.2)
            last_supervisor_pid = _find_listening_pid(supervisor_host, supervisor_port)
        else:
            last_supervisor_listening = True
            last_supervisor_pid = None
        new_supervisor = bool(
            last_supervisor_listening
            and (
                previous_supervisor_pid is None
                or (last_supervisor_pid is not None and last_supervisor_pid != previous_supervisor_pid)
            )
        )

        if (
            new_supervisor
            and last_listening
            and last_root_pids
        ):
            host, port = live_host_port or (configured_host, configured_port)
            return {
                "active": True,
                "listening": True,
                "supervisor_listening": bool(last_supervisor_listening),
                "supervisor_pid": last_supervisor_pid,
                "worker_pids": last_root_pids,
                "host": host,
                "port": int(port),
                "url": f"http://{host}:{int(port)}",
            }
        time.sleep(max(poll_interval, 0.05))

    raise RuntimeError(
        f"timed out waiting for scheduled task {task_name} to restart\n"
        f"worker pids: {last_root_pids or 'none'}\n"
        f"supervisor pid: {last_supervisor_pid or 'unknown'} "
        f"(previous: {previous_supervisor_pid or 'unknown'})\n"
        f"runtime listening: {last_listening}\n"
        f"supervisor listening: {last_supervisor_listening}"
    )


def _parse_wrapper_host_port(wrapper: Path) -> tuple[str, int] | None:
    """
    Best-effort extract `--host` / `--port` from our generated wrapper scripts.

    - Linux/macOS wrapper is a small bash script with an `exec ... --host X --port Y` line.
    - Windows wrapper is PowerShell and contains an args array with '--host', 'X', '--port', 'Y'.
    """
    try:
        text = wrapper.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    host = None
    port = None

    # Common patterns.
    m_host = re.search(r"(?:^|\s)--host\s+([0-9A-Za-z_.:\[\]-]+)", text, flags=re.IGNORECASE | re.MULTILINE)
    if m_host:
        host = m_host.group(1).strip().strip("'\"")
    m_port = re.search(r"(?:^|\s)--port\s+([0-9]{2,6})", text, flags=re.IGNORECASE | re.MULTILINE)
    if m_port:
        try:
            port = int(m_port.group(1))
        except Exception:
            port = None

    if not host or not port:
        return None
    return host, port


def _parse_wrapper_env(wrapper: Path) -> dict[str, str]:
    try:
        text = wrapper.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return {}

    env: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m = re.match(r"^\$env:([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(['\"])(.*)\2\s*$", line)
        if m:
            key = m.group(1)
            value = m.group(3)
            quote = m.group(2)
            if quote == "'":
                value = value.replace("''", "'")
            env[key] = value
            continue

        m = re.match(r"^export\s+([A-Za-z_][A-Za-z0-9_]*)=(['\"])(.*)\2\s*$", line)
        if m:
            key = m.group(1)
            value = m.group(3)
            quote = m.group(2)
            if quote == "'":
                value = value.replace("'\"'\"'", "'")
            env[key] = value
            continue

    return env


def _parse_wrapper_python(wrapper: Path) -> str | None:
    try:
        text = wrapper.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None
    m = re.search(r"^\$py\s*=\s*(['\"])(.*)\1\s*$", text, flags=re.MULTILINE)
    if m:
        value = m.group(2)
        if m.group(1) == "'":
            value = value.replace("''", "'")
        return value.strip() or None
    m = re.search(r"^exec\s+(['\"])(.*?)\1(?:\s|$)", text, flags=re.MULTILINE)
    if m:
        return m.group(2).replace("'\"'\"'", "'").strip() or None
    return None


def _wrapper_control_plane_payload(wrapper: Path, *, base_dir: Path | str | None) -> dict[str, object]:
    python_raw = _parse_wrapper_python(wrapper) if wrapper.exists() else None
    if not python_raw:
        return {}
    payload: dict[str, object] = {"wrapper_python": python_raw}
    mode = _parse_wrapper_env(wrapper).get(SOURCE_MODE_ENV)
    if mode:
        payload["supervisor_source_mode"] = mode
    try:
        payload["wrapper_python_is_core_slot"] = is_core_slot_path(python_raw, base_dir=Path(base_dir).expanduser().resolve() if base_dir else None)
    except Exception:
        payload["wrapper_python_is_core_slot"] = is_core_slot_path(python_raw)
    return payload


def _windows_task_name() -> str:
    return "AdaOS"


def _windows_wrapper_path(base_dir: Path) -> Path:
    return (base_dir / "runtime" / "autostart" / "adaos-autostart.ps1").resolve()


def _legacy_windows_wrapper_path(base_dir: Path) -> Path:
    return (base_dir / "bin" / "adaos-autostart.ps1").resolve()


def _parse_windows_task_info(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip().lower()
        value = value.strip()
        if key:
            out[key] = value
    return out


def _extract_task_wrapper_from_command(command: str | None) -> str | None:
    raw = str(command or "").strip()
    if not raw:
        return None
    launcher = re.search(r'\bpythonw\.exe"?\s+-I\s+-S\s+"([^"]+\.pyw)"$', raw, flags=re.IGNORECASE)
    if launcher:
        return str(Path(launcher.group(1)).with_suffix(".ps1"))
    m = re.search(r'-File\s+"([^"]+)"', raw, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.search(r"-File\s+'([^']+)'", raw, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m = re.search(r"-File\s+(\S+)", raw, flags=re.IGNORECASE)
    if m:
        return m.group(1).strip().strip("'\"")
    return None


def _linux_service_name() -> str:
    return "adaos.service"


def _macos_label() -> str:
    return "com.adaos.autostart"


def _linux_service_path_user() -> Path:
    return (_home() / ".config" / "systemd" / "user" / _linux_service_name()).resolve()


def _linux_service_path_system() -> Path:
    return (Path("/etc/systemd/system") / _linux_service_name()).resolve()


def _linux_has_systemd_pid1() -> bool:
    try:
        comm = Path("/proc/1/comm").read_text(encoding="utf-8", errors="replace").strip().lower()
    except Exception:
        comm = ""
    if comm == "systemd":
        return True
    try:
        exe = Path("/proc/1/exe").resolve()
    except Exception:
        exe = None
    return bool(exe and exe.name.lower().startswith("systemd"))


def _linux_user_bus_path() -> Path | None:
    """
    systemctl --user talks to the user's systemd manager over the session D-Bus.
    In most distros that means a socket at $XDG_RUNTIME_DIR/bus.
    """
    xdg = str(os.getenv("XDG_RUNTIME_DIR") or "").strip()
    if xdg:
        try:
            candidate = (Path(xdg).expanduser().resolve() / "bus").resolve()
        except Exception:
            candidate = None
        if candidate is not None and candidate.exists():
            return candidate
    # Fallback for environments where XDG_RUNTIME_DIR isn't set but the address is.
    addr = str(os.getenv("DBUS_SESSION_BUS_ADDRESS") or "").strip()
    m = re.search(r"unix:path=([^,]+)", addr)
    if m:
        try:
            candidate = Path(m.group(1)).expanduser().resolve()
        except Exception:
            candidate = None
        if candidate is not None and candidate.exists():
            return candidate
    return None


def _linux_systemctl_user_available() -> bool:
    if not _is_linux():
        return False
    if not shutil_which("systemctl"):
        return False
    return _linux_user_bus_path() is not None


def _linux_systemctl_system_available() -> bool:
    if not _is_linux():
        return False
    if not shutil_which("systemctl"):
        return False
    return _linux_is_root() and _linux_has_systemd_pid1()


def _linux_systemctl_user_unavailable_hint(*, user_service_path: Path, wrapper: Path) -> str:
    bus = _linux_user_bus_path()
    bus_str = str(bus) if bus is not None else ""
    parts = [
        "systemctl --user is not available (no user session D-Bus).",
        "",
        "This usually happens when running as root, over SSH without a login session, or inside a container without systemd.",
        "",
        "Generated files (already written):",
        f"- service: {user_service_path}",
        f"- wrapper: {wrapper}",
        "",
        "Fix options:",
        "- Run AdaOS under a regular user with a proper login session.",
        "- If you need it to run without logging in, enable lingering: `loginctl enable-linger <user>` and re-login.",
        "- Ensure `XDG_RUNTIME_DIR` points to `/run/user/<uid>` and the bus socket exists (typically `/run/user/<uid>/bus`).",
        "- If you're in a Proxmox CT/LXC: enable systemd in the container, or use the system service mode (root).",
    ]
    if bus_str:
        parts.append(f"- Detected bus socket: {bus_str}")
    parts += [
        "",
        "After the session bus is available, you can enable the service manually:",
        "- `systemctl --user daemon-reload`",
        f"- `systemctl --user enable --now {_linux_service_name()}`",
    ]
    return "\n".join(parts).strip()


def _linux_systemctl_system_unavailable_hint(*, wrapper: Path) -> str:
    parts = [
        "systemctl (system scope) is not available.",
        "",
        "This usually means one of:",
        "- you're not root, or",
        "- PID 1 is not systemd (common in LXC containers without systemd), or",
        "- systemd isn't running properly inside the container.",
        "",
        f"Wrapper script (already written): {wrapper}",
        "",
        "Fix options (Proxmox CT/LXC):",
        "- Enable systemd inside the container (often requires `nesting=1` and `keyctl=1`) and reboot CT.",
        "- Or use a different supervisor (cron, pm2, etc.) instead of systemd.",
    ]
    return "\n".join(parts).strip()


def _linux_should_prefer_system_scope(scope: Literal["auto", "user", "system"], *, run_as: str | None = None) -> bool:
    scope_norm = str(scope or "auto").strip().lower()
    run_as_user = str(run_as or "").strip()
    if scope_norm == "system":
        return True
    if scope_norm != "auto":
        return False
    if run_as_user:
        return True
    return bool(_linux_is_root() and _linux_has_systemd_pid1())


def _best_effort_remove(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except Exception:
        pass


_LINUX_SYSTEM_SERVICE_RESOURCE_LIMITS = (
    "LimitNOFILE=524288",
    "MemoryHigh=2200M",
    "MemoryMax=3000M",
    "MemorySwapMax=1024M",
    "OOMPolicy=stop",
)


def _linux_write_service_file(
    service_path: Path,
    *,
    wrapper: Path,
    scope: Literal["user", "system"],
    run_as: str | None = None,
) -> None:
    unit_lines = [
        "[Unit]",
        "Description=AdaOS",
        "After=network-online.target",
        "Wants=network-online.target",
        "StartLimitIntervalSec=300",
        "StartLimitBurst=10",
        "",
        "[Service]",
        "Type=simple",
        "KillMode=process",
        f"ExecStart={wrapper}",
        "Restart=always",
        "RestartSec=3",
        "Environment=PYTHONUNBUFFERED=1",
        *LINUX_SERVICE_PRIORITY,
    ]
    if scope == "system":
        unit_lines += list(_LINUX_SYSTEM_SERVICE_RESOURCE_LIMITS)
    if scope == "system" and run_as:
        unit_lines += [f"User={run_as}", f"Group={run_as}"]
    unit_lines += [
        "",
        "[Install]",
        "WantedBy=default.target" if scope == "user" else "WantedBy=multi-user.target",
        "",
    ]
    _write_text(
        service_path,
        "\n".join(unit_lines),
    )


def ensure_linux_process_handoff_unit() -> dict[str, object]:
    """Keep runtime children alive while the supervisor binary restarts itself."""
    if not _is_linux():
        return {"ok": True, "changed": False, "skipped": True, "reason": "linux_required"}
    candidates: list[tuple[str, Path]] = []
    if _linux_is_root() and _linux_has_systemd_pid1():
        candidates.append(("system", _linux_service_path_system()))
    candidates.append(("user", _linux_service_path_user()))
    selected = next(((scope, path) for scope, path in candidates if path.exists()), None)
    if selected is None:
        return {"ok": True, "changed": False, "skipped": True, "reason": "service_unit_not_found"}
    scope, path = selected
    text = path.read_text(encoding="utf-8", errors="replace")
    if "Description=AdaOS" not in text or "adaos-autostart" not in text:
        return {
            "ok": False,
            "changed": False,
            "reason": "service_unit_not_owned",
            "path": str(path),
            "scope": scope,
        }
    lines = text.splitlines()
    service_index = next((index for index, line in enumerate(lines) if line.strip() == "[Service]"), None)
    if service_index is None:
        return {"ok": False, "changed": False, "reason": "service_section_missing",
                "path": str(path), "scope": scope}
    # Only rewrite the owned service's instructions; preserve other unit sections.
    end = next((i for i in range(service_index + 1, len(lines))
                if lines[i].strip().startswith("[")), len(lines))
    required = {item.split("=", 1)[0]: item for item in ("KillMode=process", *LINUX_SERVICE_PRIORITY)}
    current = lines[service_index + 1:end]
    missing = dict(required)
    new_section = []
    for line in current:
        key = line.strip().split("=", 1)[0]
        if key not in required:
            new_section.append(line)
        elif key in missing:
            new_section.append(missing.pop(key))
    new_section = list(missing.values()) + new_section
    changed = current != new_section
    lines[service_index + 1:end] = new_section
    if changed:
        _write_text(path, "\n".join(lines) + "\n")
        command = _linux_systemctl_cmd(scope, "daemon-reload")
        reloaded = _run(command)
        if reloaded.returncode != 0:
            raise RuntimeError(
                f"failed to reload systemd after AdaOS handoff unit update: "
                f"{str(reloaded.stderr or reloaded.stdout or '').strip()}"
            )
    return {
        "ok": True,
        "changed": changed,
        "path": str(path),
        "scope": scope,
        "kill_mode": "process",
    }


def _linux_user_exists(username: str) -> bool:
    name = str(username or "").strip()
    if not name:
        return False
    proc = _run(["id", "-u", name])
    return proc.returncode == 0


def _linux_create_system_user(username: str) -> None:
    """
    Best-effort creation of a service user for Ubuntu/Debian environments.
    """
    name = str(username or "").strip()
    if not name:
        raise RuntimeError("invalid username")
    if _linux_user_exists(name):
        return
    proc = _run(["useradd", "--system", "--create-home", "--shell", "/usr/sbin/nologin", name])
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or f"failed to create user: {name}").strip())


def _linux_paths_safe_for_run_as(spec: AutostartSpec, *, run_as: str) -> tuple[bool, str]:
    """
    Running as a non-root user can't work if the Python executable or base dir
    lives under /root (common in dev installs).
    """
    user = str(run_as or "").strip()
    if not user or user == "root":
        return True, ""
    python_path = str(spec.argv[0] or "").strip()
    base_dir = str(spec.env.get("ADAOS_BASE_DIR") or "").strip()
    shared_dotenv = str(spec.env.get("ADAOS_SHARED_DOTENV_PATH") or "").strip()
    bad: list[str] = []
    for label, value in [
        ("python", python_path),
        ("ADAOS_BASE_DIR", base_dir),
        ("ADAOS_SHARED_DOTENV_PATH", shared_dotenv),
    ]:
        if value.startswith("/root/") or value == "/root" or value.startswith("/root\\"):
            bad.append(f"{label}={value}")
    if not bad:
        return True, ""
    hint = "\n".join(
        [
            "cannot run AdaOS as a non-root user because paths point to /root:",
            *[f"- {x}" for x in bad],
            "",
            "Fix options:",
            "- Install AdaOS/venv outside /root (e.g. /opt/adaos) and use a base dir like /var/lib/adaos.",
            "- Or run autostart as root (system scope) without --run-as.",
            "",
            "Tip: you can override the base dir for autostart via `adaos autostart enable --base-dir /var/lib/adaos`.",
        ]
    ).strip()
    return False, hint


def enable(
    ctx: AgentContext,
    spec: AutostartSpec,
    *,
    force: bool = True,
    scope: Literal["auto", "user", "system"] = "auto",
    run_as: str | None = None,
    create_user: bool = False,
) -> dict:
    scope_norm = str(scope or "auto").strip().lower()
    if scope_norm not in {"auto", "user", "system"}:
        raise RuntimeError(f"invalid autostart scope: {scope!r} (expected auto|user|system)")
    scope = scope_norm  # type: ignore[assignment]

    # Reject an invalid service-user/path combination before inspecting any
    # private state or allocating/preflighting a runtime source.
    run_as_user = str(run_as or "").strip() or None
    if (
        _is_linux()
        and run_as_user
        and run_as_user != "root"
        and _linux_should_prefer_system_scope(scope, run_as=run_as_user)
        and shutil_which("systemctl")
        and _linux_is_root()
        and _linux_has_systemd_pid1()
    ):
        ok, hint = _linux_paths_safe_for_run_as(spec, run_as=run_as_user)
        if not ok:
            raise RuntimeError(hint)

    base_dir = _base_dir_from_spec(ctx, spec)
    from adaos.services.realtime_profile import validate_realtime_profile
    from adaos.services.runtime_dotenv import runtime_dotenv_overrides

    shared_dotenv = spec.env.get("ADAOS_SHARED_DOTENV_PATH")
    effective_env = {**os.environ, **spec.env}
    if shared_dotenv:
        effective_env.update(runtime_dotenv_overrides(shared_dotenv))
    try:
        validate_realtime_profile(
            effective_env.get("ADAOS_REALTIME_IMPLEMENTATION") or "python",
            base_dir=base_dir, env=effective_env,
        )
    except ValueError as exc:
        raise RuntimeError(str(exc)) from None
    checkout = spec.env.get(SOURCE_MODE_ENV) == CHECKOUT_SOURCE_MODE
    if checkout:
        from adaos.services.runtime_paths import source_checkout_base_dir_conflict
        if source_checkout_base_dir_conflict(base_dir):
            raise RuntimeError("source checkout cannot be the autostart runtime base")
        try:
            source = CheckoutRuntimeSource.resolve(
                spec.argv[spec.argv.index("--checkout") + 1],
                spec.argv[spec.argv.index("--checkout-python") + 1],
            )
        except (IndexError, ValueError) as exc:
            raise RuntimeError("invalid checkout autostart specification") from exc
        existing = status(ctx)
        wrapper = str(existing.get("wrapper") or "").strip()
        expected_wrapper = _windows_wrapper_path(base_dir) if _is_windows() else base_dir / "bin/adaos-autostart.sh"
        existing_env = _parse_wrapper_env(Path(wrapper)) if wrapper else {}
        if existing.get("enabled") and (
                not wrapper or Path(wrapper).resolve() != expected_wrapper.resolve()
                or existing_env.get(SOURCE_MODE_ENV) != CHECKOUT_SOURCE_MODE
                or existing_env.get("ADAOS_ROOT_REPO_ROOT") != str(source.repo_root)
                or _parse_wrapper_python(Path(wrapper)) != str(source.python)):
            raise RuntimeError("existing autostart belongs to another source profile; explicit operator migration required")
        if not existing.get("enabled") and existing.get("listening"):
            raise RuntimeError("an existing node owner is listening; stop it explicitly before registering checkout autostart")
        source.preflight(base_dir=base_dir)
    else:
        _bootstrap_core_slot(ctx, token=spec.env.get("ADAOS_TOKEN"))
    if _is_windows():
        wrapper = _windows_wrapper_path(base_dir)
        _write_wrapper_windows(wrapper, argv=spec.argv, env=spec.env)
        name = _windows_task_name()
        reliability = _register_windows_task(
            name, wrapper=wrapper,
            working_directory=Path(spec.env.get("ADAOS_ROOT_REPO_ROOT") or wrapper.parent),
            force=force,
        )
        return {
            "ok": True,
            "platform": "windows",
            "wrapper": str(wrapper),
            "task": name,
            "reliability": reliability,
        }

    bin_dir = (base_dir / "bin").resolve()
    if _is_linux():
        run_as_user = str(run_as or "").strip() or None
        prefer_system_scope = _linux_should_prefer_system_scope(scope, run_as=run_as_user)
        wrapper = (bin_dir / "adaos-autostart.sh").resolve()
        _write_wrapper_sh(wrapper, argv=spec.argv, env=spec.env)
        cli_shim = _install_linux_cli_shim(spec) if _linux_is_root() and not checkout else None
        user_service_path = _linux_service_path_user()

        if not prefer_system_scope:
            _linux_write_service_file(user_service_path, wrapper=wrapper, scope="user")

        # Prefer user service when explicitly requested, or for non-root auto mode.
        if (not prefer_system_scope) and (scope in {"auto", "user"}) and shutil_which("systemctl") and _linux_systemctl_user_available():
            _run(["systemctl", "--user", "daemon-reload"])
            enabled = _run(["systemctl", "--user", "enable", "--now", _linux_service_name()])
            if enabled.returncode != 0:
                raise RuntimeError((enabled.stderr or enabled.stdout or "failed to enable systemd user service").strip())
            result = {
                "ok": True,
                "platform": "linux",
                "scope": "user",
                "wrapper": str(wrapper),
                "service": str(user_service_path),
            }
            if cli_shim is not None:
                result["cli_shim"] = cli_shim
            return result

        # Prefer system scope for root / server environments where user services do not survive a reboot reliably.
        if prefer_system_scope and shutil_which("systemctl") and _linux_is_root() and _linux_has_systemd_pid1():
            if run_as_user and run_as_user != "root":
                if create_user:
                    _linux_create_system_user(run_as_user)
                elif not _linux_user_exists(run_as_user):
                    raise RuntimeError(f"user does not exist: {run_as_user} (use --create-user to create it)")

            if shutil_which("systemctl") and _linux_systemctl_user_available():
                _run(["systemctl", "--user", "disable", "--now", _linux_service_name()])
                _run(["systemctl", "--user", "daemon-reload"])
            _best_effort_remove(user_service_path)

            system_service_path = _linux_service_path_system()
            _linux_write_service_file(system_service_path, wrapper=wrapper, scope="system", run_as=run_as_user)
            _run(["systemctl", "daemon-reload"])
            enabled = _run(["systemctl", "enable", "--now", _linux_service_name()])
            if enabled.returncode != 0:
                raise RuntimeError((enabled.stderr or enabled.stdout or "failed to enable systemd system service").strip())
            result = {
                "ok": True,
                "platform": "linux",
                "scope": "system",
                "run_as": run_as_user or "root",
                "wrapper": str(wrapper),
                "service": str(system_service_path),
                "user_service": str(user_service_path),
            }
            if cli_shim is not None:
                result["cli_shim"] = cli_shim
            return result

        if scope == "user" and shutil_which("systemctl") and not _linux_systemctl_user_available():
            raise RuntimeError(_linux_systemctl_user_unavailable_hint(user_service_path=user_service_path, wrapper=wrapper))

        if scope == "system" and shutil_which("systemctl") and not _linux_systemctl_system_available():
            raise RuntimeError(_linux_systemctl_system_unavailable_hint(wrapper=wrapper))

        if scope == "auto" and shutil_which("systemctl") and (not _linux_systemctl_user_available()) and (not _linux_systemctl_system_available()):
            raise RuntimeError(
                "\n".join(
                    [
                        "cannot enable autostart: neither systemctl --user nor systemctl (system) is available.",
                        "",
                        _linux_systemctl_user_unavailable_hint(user_service_path=user_service_path, wrapper=wrapper),
                        "",
                        _linux_systemctl_system_unavailable_hint(wrapper=wrapper),
                    ]
                ).strip()
            )

        result = {"ok": True, "platform": "linux", "wrapper": str(wrapper), "service": str(user_service_path)}
        if cli_shim is not None:
            result["cli_shim"] = cli_shim
        return result

    if _is_macos():
        wrapper = (bin_dir / "adaos-autostart.sh").resolve()
        _write_wrapper_sh(wrapper, argv=spec.argv, env=spec.env)
        agent_dir = (_home() / "Library" / "LaunchAgents").resolve()
        plist_path = (agent_dir / f"{_macos_label()}.plist").resolve()
        logs_dir = ctx.paths.logs_dir()
        logs_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = (logs_dir / "autostart.out.log").resolve()
        stderr_path = (logs_dir / "autostart.err.log").resolve()
        plist = "\n".join(
            [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
                '<plist version="1.0">',
                "<dict>",
                "  <key>Label</key>",
                f"  <string>{_macos_label()}</string>",
                "  <key>ProgramArguments</key>",
                "  <array>",
                "    <string>/bin/bash</string>",
                "    <string>-lc</string>",
                f"    <string>{wrapper}</string>",
                "  </array>",
                "  <key>RunAtLoad</key>",
                "  <true/>",
                "  <key>KeepAlive</key>",
                "  <true/>",
                "  <key>StandardOutPath</key>",
                f"  <string>{stdout_path}</string>",
                "  <key>StandardErrorPath</key>",
                f"  <string>{stderr_path}</string>",
                "</dict>",
                "</plist>",
                "",
            ]
        )
        _write_text(plist_path, plist)

        if shutil_which("launchctl"):
            uid = str(os.getuid()) if hasattr(os, "getuid") else ""
            domain = f"gui/{uid}" if uid else "gui"
            _run(["launchctl", "bootout", domain, str(plist_path)])
            boot = _run(["launchctl", "bootstrap", domain, str(plist_path)])
            if boot.returncode != 0:
                legacy = _run(["launchctl", "load", "-w", str(plist_path)])
                if legacy.returncode != 0:
                    raise RuntimeError((legacy.stderr or legacy.stdout or boot.stderr or boot.stdout or "failed to enable launchd agent").strip())

        return {"ok": True, "platform": "macos", "wrapper": str(wrapper), "plist": str(plist_path)}

    raise RuntimeError(f"autostart is not supported on platform: {platform.platform()}")


def refresh_wrapper(ctx: AgentContext, spec: AutostartSpec) -> dict[str, object]:
    """Rewrite the existing autostart wrapper without changing service state."""
    base_dir = _base_dir_from_spec(ctx, spec)
    platform_name = "windows" if _is_windows() else ("linux" if _is_linux() else ("macos" if _is_macos() else "unknown"))
    try:
        info = status(ctx)
    except Exception:
        info = {}
    wrapper_raw = str(info.get("wrapper") or "").strip() if isinstance(info, dict) else ""
    if wrapper_raw:
        wrapper = Path(wrapper_raw).expanduser().resolve()
    elif _is_windows():
        wrapper = _windows_wrapper_path(base_dir)
    else:
        wrapper = (base_dir / "bin" / "adaos-autostart.sh").resolve()
    before = _wrapper_control_plane_payload(wrapper, base_dir=base_dir)
    if (_parse_wrapper_env(wrapper).get(SOURCE_MODE_ENV) == CHECKOUT_SOURCE_MODE
            and spec.env.get(SOURCE_MODE_ENV) != CHECKOUT_SOURCE_MODE):
        raise RuntimeError("managed-slot refresh cannot replace explicit checkout autostart")
    cli_shim_before = _linux_cli_shim_status(base_dir=base_dir) if _is_linux() and _linux_is_root() else None
    task_reliability = None
    if _is_windows():
        _write_wrapper_windows(wrapper, argv=spec.argv, env=spec.env)
        if info.get("enabled"):
            task_reliability = _ensure_windows_task_reliability(_windows_task_name(), wrapper=wrapper)
    elif _is_linux() or _is_macos():
        _write_wrapper_sh(wrapper, argv=spec.argv, env=spec.env)
    else:
        raise RuntimeError(f"autostart wrapper refresh is not supported on platform: {platform.platform()}")
    cli_shim_install = _install_linux_cli_shim(spec) if _is_linux() and _linux_is_root() else None
    cli_shim_after = _linux_cli_shim_status(base_dir=base_dir) if cli_shim_install is not None else None
    after = _wrapper_control_plane_payload(wrapper, base_dir=base_dir)
    result: dict[str, object] = {
        "ok": True,
        "platform": platform_name,
        "wrapper": str(wrapper),
        "scope": str(info.get("scope") or "") if isinstance(info, dict) else "",
        "before": before,
        "after": after,
        "changed": before != after,
    }
    if cli_shim_install is not None:
        result["cli_shim"] = {
            "install": cli_shim_install,
            "before": cli_shim_before,
            "after": cli_shim_after,
            "changed": cli_shim_before != cli_shim_after,
        }
    if task_reliability is not None:
        result["task_reliability"] = task_reliability
        result["changed"] = bool(result["changed"] or task_reliability["changed"])
    return result


def refresh_runtime_wrapper(
    *,
    base_dir: str | Path,
    host: str = DEFAULT_LOOPBACK_HOST,
    port: int = DEFAULT_RUNTIME_PORT,
) -> dict[str, object]:
    """Refresh the control wrapper without constructing a database-backed context."""
    settings = Settings.from_sources().with_overrides(
        base_dir=Path(base_dir).expanduser().resolve()
    )
    ctx = cast(
        AgentContext,
        _AutostartPathContext(settings=settings, paths=PathProvider(settings)),
    )
    spec = default_spec(ctx, host=host, port=port)
    return refresh_wrapper(ctx, spec)


def disable(ctx: AgentContext) -> dict:
    base_dir = ctx.paths.base_dir()
    bin_dir = (base_dir / "bin").resolve()

    if _is_windows():
        name = _windows_task_name()
        proc = _run(["schtasks", "/Delete", "/F", "/TN", name])
        ok = proc.returncode == 0
        wrapper = _windows_wrapper_path(base_dir)
        worker = _stop_live_autostart_worker(base_dir=base_dir, wrapper=wrapper)
        if ok:
            legacy = _legacy_windows_wrapper_path(base_dir)
            for path in (wrapper, wrapper.with_suffix(".pyw"), legacy, legacy.with_suffix(".pyw")):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        return {"ok": ok, "platform": "windows", "task": name, "worker": worker}

    if _is_linux():
        user_service_path = _linux_service_path_user()
        system_service_path = _linux_service_path_system()

        if shutil_which("systemctl") and _linux_systemctl_user_available():
            _run(["systemctl", "--user", "disable", "--now", _linux_service_name()])
            _run(["systemctl", "--user", "daemon-reload"])
        if shutil_which("systemctl") and _linux_is_root() and _linux_has_systemd_pid1():
            _run(["systemctl", "disable", "--now", _linux_service_name()])
            _run(["systemctl", "daemon-reload"])

        if user_service_path.exists():
            try:
                user_service_path.unlink()
            except Exception:
                pass
        if system_service_path.exists():
            try:
                system_service_path.unlink()
            except Exception:
                pass
        wrapper = (bin_dir / "adaos-autostart.sh").resolve()
        worker = _stop_live_autostart_worker(base_dir=base_dir, wrapper=wrapper)
        if wrapper.exists():
            try:
                wrapper.unlink()
            except Exception:
                pass
        return {
            "ok": True,
            "platform": "linux",
            "user_service": str(user_service_path),
            "system_service": str(system_service_path),
            "worker": worker,
        }

    if _is_macos():
        plist_path = (_home() / "Library" / "LaunchAgents" / f"{_macos_label()}.plist").resolve()
        if shutil_which("launchctl"):
            uid = str(os.getuid()) if hasattr(os, "getuid") else ""
            domain = f"gui/{uid}" if uid else "gui"
            _run(["launchctl", "bootout", domain, str(plist_path)])
            _run(["launchctl", "unload", "-w", str(plist_path)])
        if plist_path.exists():
            try:
                plist_path.unlink()
            except Exception:
                pass
        wrapper = (bin_dir / "adaos-autostart.sh").resolve()
        worker = _stop_live_autostart_worker(base_dir=base_dir, wrapper=wrapper)
        if wrapper.exists():
            try:
                wrapper.unlink()
            except Exception:
                pass
        return {"ok": True, "platform": "macos", "plist": str(plist_path), "worker": worker}

    raise RuntimeError(f"autostart is not supported on platform: {platform.platform()}")


def status(ctx: AgentContext, *, probe_live: bool = True) -> dict:
    base_dir = ctx.paths.base_dir()
    bin_dir = (base_dir / "bin").resolve()

    if _is_windows():
        name = _windows_task_name()
        proc = _run(["schtasks", "/Query", "/TN", name, "/V", "/FO", "LIST"])
        task_info = _parse_windows_task_info(proc.stdout or "")
        expected_wrapper = _windows_wrapper_path(base_dir)
        task_to_run = task_info.get("task to run") or ""
        registered_wrapper_raw = _extract_task_wrapper_from_command(task_to_run)
        registered_wrapper = Path(registered_wrapper_raw).expanduser().resolve() if registered_wrapper_raw else None
        wrapper = registered_wrapper or expected_wrapper
        if registered_wrapper is None and proc.returncode == 0 and not wrapper.is_file():
            legacy_wrapper = _legacy_windows_wrapper_path(base_dir)
            if legacy_wrapper.is_file():
                wrapper = legacy_wrapper
        wrapper_env = _parse_wrapper_env(wrapper) if wrapper.exists() else {}
        scheduled_state_raw = str(task_info.get("scheduled task state") or "").strip().lower()
        run_state_raw = str(task_info.get("status") or "").strip().lower()
        enabled = proc.returncode == 0 and scheduled_state_raw not in {"disabled"}
        active = proc.returncode == 0 and run_state_raw in {"running"}
        host_port = _parse_wrapper_host_port(wrapper) if wrapper.exists() else None
        configured_host, configured_port = host_port or (DEFAULT_LOOPBACK_HOST, DEFAULT_RUNTIME_PORT)
        live_host_port = (
            _discover_live_control_bind(configured_host, configured_port)
            if probe_live and proc.returncode == 0 else None
        )
        active_basis = "scheduled_task_status"
        if live_host_port is not None and not active:
            active = True
            active_basis = "live_control_bind"
        host, port = live_host_port or (configured_host, configured_port)
        listening = bool(live_host_port) if active else False
        payload = {
            "platform": "windows",
            "enabled": enabled,
            "active": active,
            "active_basis": active_basis,
            "listening": listening,
            "host": host,
            "port": port,
            "url": f"http://{host}:{int(port)}",
            "task": name,
            "wrapper": str(wrapper),
            "expected_wrapper": str(expected_wrapper),
        }
        if wrapper_env:
            payload["wrapper_env"] = wrapper_env
            wrapper_base_dir = str(wrapper_env.get("ADAOS_BASE_DIR") or "").strip()
            if wrapper_base_dir:
                payload["base_dir"] = str(Path(wrapper_base_dir).expanduser().resolve())
            wrapper_shared_dotenv = str(wrapper_env.get("ADAOS_SHARED_DOTENV_PATH") or "").strip()
            if wrapper_shared_dotenv:
                payload["shared_dotenv_path"] = str(Path(wrapper_shared_dotenv).expanduser().resolve())
            supervisor_host = str(wrapper_env.get("ADAOS_SUPERVISOR_HOST") or "").strip()
            supervisor_port = str(wrapper_env.get("ADAOS_SUPERVISOR_PORT") or "").strip()
            if supervisor_port:
                payload["supervisor_url"] = f"http://{supervisor_host or DEFAULT_LOOPBACK_HOST}:{supervisor_port}"
        payload.update(_wrapper_control_plane_payload(wrapper, base_dir=payload.get("base_dir") or ctx.paths.base_dir()))
        core_update_status = _core_update_status_from_base_dir(payload.get("base_dir") or ctx.paths.base_dir())
        if core_update_status:
            payload["core_update_status"] = core_update_status
        if (configured_host, configured_port) != (host, port):
            payload["configured_host"] = configured_host
            payload["configured_port"] = configured_port
            payload["configured_url"] = f"http://{configured_host}:{int(configured_port)}"
            payload["live_url"] = f"http://{host}:{int(port)}"
        if task_to_run:
            payload["task_to_run"] = task_to_run
        if registered_wrapper is not None:
            payload["registered_wrapper"] = str(registered_wrapper)
            payload["wrapper_matches_expected"] = registered_wrapper == expected_wrapper
        if run_state_raw or scheduled_state_raw:
            payload["task_state"] = run_state_raw or scheduled_state_raw
        if scheduled_state_raw:
            payload["scheduled_task_state"] = scheduled_state_raw
        if probe_live:
            _attach_server_owner(payload)
        return payload

    if _is_linux():
        user_service_path = _linux_service_path_user()
        system_service_path = _linux_service_path_system()

        def _parse_execstart(path: Path) -> Path | None:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                return None
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("ExecStart="):
                    value = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if not value:
                        return None
                    try:
                        return Path(value).expanduser().resolve()
                    except Exception:
                        return None
            return None

        def _query_user() -> dict[str, object]:
            enabled = user_service_path.exists()
            active = None
            if shutil_which("systemctl") and _linux_systemctl_user_available():
                is_enabled = _run(["systemctl", "--user", "is-enabled", _linux_service_name()])
                enabled = is_enabled.returncode == 0
                is_active = _run(["systemctl", "--user", "is-active", _linux_service_name()])
                active = is_active.returncode == 0
            return {"scope": "user", "enabled": bool(enabled), "active": active, "service_path": user_service_path}

        def _query_system() -> dict[str, object]:
            enabled = system_service_path.exists()
            active = None
            if shutil_which("systemctl") and _linux_is_root() and _linux_has_systemd_pid1():
                is_enabled = _run(["systemctl", "is-enabled", _linux_service_name()])
                enabled = is_enabled.returncode == 0
                is_active = _run(["systemctl", "is-active", _linux_service_name()])
                active = is_active.returncode == 0
            return {"scope": "system", "enabled": bool(enabled), "active": active, "service_path": system_service_path}

        candidates: list[dict[str, object]] = []
        if _linux_is_root() and _linux_has_systemd_pid1():
            candidates.append(_query_system())
        if _linux_systemctl_user_available() or user_service_path.exists():
            candidates.append(_query_user())
        if not candidates:
            candidates.append(_query_user())

        def _candidate_rank(item: dict[str, object]) -> tuple[bool, bool, bool]:
            return (
                item.get("active") is True,
                item.get("enabled") is True,
                item.get("scope") == "system" and _linux_is_root() and _linux_has_systemd_pid1(),
            )

        selected = max(candidates, key=_candidate_rank)
        scope = str(selected.get("scope") or "user")
        enabled = bool(selected.get("enabled"))
        active = selected.get("active")
        service_path = Path(selected.get("service_path") or user_service_path)

        wrapper = (bin_dir / "adaos-autostart.sh").resolve()
        wrapper_from_service = _parse_execstart(service_path) if service_path.exists() else None
        if wrapper_from_service is not None:
            wrapper = wrapper_from_service
        wrapper_env = _parse_wrapper_env(wrapper) if wrapper.exists() else {}

        host_port = _parse_wrapper_host_port(wrapper) if wrapper.exists() else None
        configured_host, configured_port = host_port or (DEFAULT_LOOPBACK_HOST, DEFAULT_RUNTIME_PORT)
        live_host_port = _discover_live_control_bind(configured_host, configured_port) if active else None
        host, port = live_host_port or (configured_host, configured_port)
        listening = bool(live_host_port) if active else False
        payload = {
            "platform": "linux",
            "scope": scope,
            "enabled": bool(enabled),
            "active": active,
            "listening": listening,
            "host": host,
            "port": port,
            "url": f"http://{host}:{int(port)}",
            "service": str(service_path),
            "user_service": str(user_service_path),
            "system_service": str(system_service_path),
            "wrapper": str(wrapper),
        }
        main_pid = _linux_service_main_pid(scope) if active else None
        if main_pid is not None:
            payload["service_main_pid"] = main_pid
        if wrapper_env:
            payload["wrapper_env"] = wrapper_env
            wrapper_base_dir = str(wrapper_env.get("ADAOS_BASE_DIR") or "").strip()
            if wrapper_base_dir:
                payload["base_dir"] = str(Path(wrapper_base_dir).expanduser().resolve())
            wrapper_shared_dotenv = str(wrapper_env.get("ADAOS_SHARED_DOTENV_PATH") or "").strip()
            if wrapper_shared_dotenv:
                payload["shared_dotenv_path"] = str(Path(wrapper_shared_dotenv).expanduser().resolve())
            supervisor_host = str(wrapper_env.get("ADAOS_SUPERVISOR_HOST") or "").strip()
            supervisor_port = str(wrapper_env.get("ADAOS_SUPERVISOR_PORT") or "").strip()
            if supervisor_port:
                payload["supervisor_url"] = f"http://{supervisor_host or DEFAULT_LOOPBACK_HOST}:{supervisor_port}"
        payload.update(_wrapper_control_plane_payload(wrapper, base_dir=payload.get("base_dir") or ctx.paths.base_dir()))
        payload["user_service_exists"] = user_service_path.exists()
        payload["system_service_exists"] = system_service_path.exists()
        payload["system_scope_preferred"] = _linux_should_prefer_system_scope("auto")
        if _linux_is_root():
            payload["cli_shim"] = _linux_cli_shim_status(base_dir=payload.get("base_dir") or ctx.paths.base_dir())
        core_update_status = _core_update_status_from_base_dir(payload.get("base_dir") or ctx.paths.base_dir())
        if core_update_status:
            payload["core_update_status"] = core_update_status
        if (configured_host, configured_port) != (host, port):
            payload["configured_host"] = configured_host
            payload["configured_port"] = configured_port
            payload["configured_url"] = f"http://{configured_host}:{int(configured_port)}"
            payload["live_url"] = f"http://{host}:{int(port)}"
        _attach_server_owner(payload)
        return payload

    if _is_macos():
        plist_path = (_home() / "Library" / "LaunchAgents" / f"{_macos_label()}.plist").resolve()
        enabled = plist_path.exists()
        active = None
        if shutil_which("launchctl") and enabled:
            uid = str(os.getuid()) if hasattr(os, "getuid") else ""
            domain = f"gui/{uid}" if uid else "gui"
            probe = _run(["launchctl", "print", f"{domain}/{_macos_label()}"])
            active = probe.returncode == 0
        wrapper = (bin_dir / "adaos-autostart.sh").resolve()
        wrapper_env = _parse_wrapper_env(wrapper) if wrapper.exists() else {}
        host_port = _parse_wrapper_host_port(wrapper) if wrapper.exists() else None
        configured_host, configured_port = host_port or (DEFAULT_LOOPBACK_HOST, DEFAULT_RUNTIME_PORT)
        live_host_port = _discover_live_control_bind(configured_host, configured_port) if active else None
        host, port = live_host_port or (configured_host, configured_port)
        listening = bool(live_host_port) if active else False
        payload = {
            "platform": "macos",
            "enabled": bool(enabled),
            "active": active,
            "listening": listening,
            "host": host,
            "port": port,
            "url": f"http://{host}:{int(port)}",
            "plist": str(plist_path),
            "wrapper": str(wrapper),
        }
        if wrapper_env:
            payload["wrapper_env"] = wrapper_env
            wrapper_base_dir = str(wrapper_env.get("ADAOS_BASE_DIR") or "").strip()
            if wrapper_base_dir:
                payload["base_dir"] = str(Path(wrapper_base_dir).expanduser().resolve())
            wrapper_shared_dotenv = str(wrapper_env.get("ADAOS_SHARED_DOTENV_PATH") or "").strip()
            if wrapper_shared_dotenv:
                payload["shared_dotenv_path"] = str(Path(wrapper_shared_dotenv).expanduser().resolve())
            supervisor_host = str(wrapper_env.get("ADAOS_SUPERVISOR_HOST") or "").strip()
            supervisor_port = str(wrapper_env.get("ADAOS_SUPERVISOR_PORT") or "").strip()
            if supervisor_port:
                payload["supervisor_url"] = f"http://{supervisor_host or DEFAULT_LOOPBACK_HOST}:{supervisor_port}"
        payload.update(_wrapper_control_plane_payload(wrapper, base_dir=payload.get("base_dir") or ctx.paths.base_dir()))
        core_update_status = _core_update_status_from_base_dir(payload.get("base_dir") or ctx.paths.base_dir())
        if core_update_status:
            payload["core_update_status"] = core_update_status
        if (configured_host, configured_port) != (host, port):
            payload["configured_host"] = configured_host
            payload["configured_port"] = configured_port
            payload["configured_url"] = f"http://{configured_host}:{int(configured_port)}"
            payload["live_url"] = f"http://{host}:{int(port)}"
        _attach_server_owner(payload)
        return payload

    return {"platform": platform.platform(), "enabled": False}


def restart_service(ctx: AgentContext) -> dict[str, object]:
    info = status(ctx)
    if not isinstance(info, dict):
        raise RuntimeError("autostart status is unavailable; cannot restart service")
    scope = str(info.get("scope") or "").strip().lower()
    service_ref = str(info.get("service") or "adaos.service").strip() or "adaos.service"
    service_name = Path(service_ref).name or "adaos.service"
    if _is_windows():
        task_name = str(info.get("task") or _windows_task_name()).strip() or _windows_task_name()
        wrapper = Path(
            str(info.get("wrapper") or _windows_wrapper_path(ctx.paths.base_dir()))
        ).expanduser().resolve()
        base_dir = Path(str(info.get("base_dir") or ctx.paths.base_dir())).expanduser().resolve()
        configured_host = str(info.get("configured_host") or info.get("host") or DEFAULT_LOOPBACK_HOST).strip()
        configured_port = int(info.get("configured_port") or info.get("port") or DEFAULT_RUNTIME_PORT)
        supervisor_url = str(info.get("supervisor_url") or "").strip()
        supervisor_parsed = urlparse(supervisor_url) if supervisor_url else None
        supervisor_host = supervisor_parsed.hostname if supervisor_parsed is not None else None
        supervisor_port = supervisor_parsed.port if supervisor_parsed is not None else None
        wrapper_env = info.get("wrapper_env") if isinstance(info.get("wrapper_env"), dict) else {}
        restartable = str(wrapper_env.get("ADAOS_AUTOSTART_SELF_RESTART") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if not restartable or not supervisor_host or not supervisor_port:
            raise RuntimeError(
                "managed Windows supervisor restart requires an active restartable wrapper; "
                "run `adaos autostart enable` first"
            )
        previous_supervisor_pid = _find_listening_pid(supervisor_host, supervisor_port)
        if previous_supervisor_pid is None:
            raise RuntimeError("managed supervisor listener is unavailable; refusing destructive task restart")
        token = str(wrapper_env.get("ADAOS_TOKEN") or _default_control_token() or "").strip()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if token:
            headers["X-AdaOS-Token"] = token
        session = requests.Session()
        session.trust_env = False
        request_payload: dict[str, object] = {}
        request_acknowledged = True
        request_error: str | None = None
        try:
            response = session.post(
                f"http://{supervisor_host}:{int(supervisor_port)}/api/supervisor/service/restart",
                headers=headers,
                json={"reason": "cli.autostart.restart"},
                timeout=(1.0, 5.0),
            )
            response.raise_for_status()
            raw_payload = response.json()
            request_payload = raw_payload if isinstance(raw_payload, dict) else {}
        except requests.HTTPError as exc:
            raise RuntimeError(f"failed to request managed supervisor restart: {type(exc).__name__}: {exc}") from exc
        except requests.RequestException as exc:
            request_acknowledged = False
            request_error = f"{type(exc).__name__}: {exc}"
        finally:
            session.close()
        payload: dict[str, object] = {
            "ok": True,
            "platform": "windows",
            "task": task_name,
            "wrapper": str(wrapper),
            "previous_supervisor_pid": previous_supervisor_pid,
            "request_acknowledged": request_acknowledged,
            "request": request_payload,
        }
        if request_error:
            payload["request_error"] = request_error
        payload.update(
            _windows_wait_for_restart_ready(
                task_name=task_name,
                base_dir=base_dir,
                wrapper=wrapper,
                configured_host=configured_host,
                configured_port=configured_port,
                supervisor_host=supervisor_host,
                supervisor_port=supervisor_port,
                previous_supervisor_pid=previous_supervisor_pid,
            )
        )
        return payload
    if sys.platform.startswith("linux"):
        if scope not in {"system", "user"}:
            raise RuntimeError(f"unsupported autostart scope for restart: {scope or 'unknown'}")
        previous_main_pid = None
        try:
            previous_main_pid = int(info.get("service_main_pid") or 0) or None
        except Exception:
            previous_main_pid = None
        configured_host = str(info.get("host") or "").strip() or None
        try:
            configured_port = int(info.get("port") or 0) or None
        except Exception:
            configured_port = None

        cmd = _linux_systemctl_cmd(scope, "restart", service_name, "--no-block")
        completed = subprocess.run(cmd, capture_output=True, timeout=10, **_text_subprocess_kwargs())
        if completed.returncode != 0:
            raise RuntimeError(
                f"failed to restart {service_name}\n"
                f"stdout:\n{(completed.stdout or '')[-4000:]}\n"
                f"stderr:\n{(completed.stderr or '')[-4000:]}"
            )
        payload: dict[str, object] = {"ok": True, "scope": scope, "service": service_name, "command": cmd}
        if service_ref != service_name:
            payload["service_ref"] = service_ref
        payload.update(
            _linux_wait_for_restart_ready(
                scope=scope,
                service_name=service_name,
                configured_host=configured_host,
                configured_port=configured_port,
                previous_main_pid=previous_main_pid,
            )
        )
        return payload
    raise RuntimeError("autostart service restart is currently supported only on Linux autostart deployments")


def shutil_which(cmd: str) -> str | None:
    import shutil

    return shutil.which(cmd)
