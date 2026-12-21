"""Explicit checkout source for the common node supervisor.

The checkout strategy never consults or writes the managed-slot selector.
Only the local supervisor invocation selects a filesystem source/interpreter;
HTTP lifecycle requests cannot substitute either path.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any, Mapping

from adaos.services.runtime_topology import (
    CHECKOUT_SOURCE_MODE as CHECKOUT_SOURCE_MODE,
    MANAGED_SLOT_SOURCE_MODE as MANAGED_SLOT_SOURCE_MODE,
    SOURCE_MODE_ENV as SOURCE_MODE_ENV,
    checkout_mode as checkout_mode,
)

_LOG = logging.getLogger("adaos.supervisor")


class RuntimeOwnershipConflict(RuntimeError):
    """An endpoint/process exists but does not prove this node's authority."""


def same_node_source_profile(expected: Mapping[str, Any], observed: Any) -> bool:
    return bool(isinstance(observed, dict) and expected.get("node_id") and all(
        observed.get(key) == expected.get(key)
        for key in ("mode", "base_dir", "node_id", "subnet_id", "checkout")
    ))

_PREPARED_SOURCE_MARKER = "ADAOS_CHECKOUT_PREFLIGHT "
_PREPARED_SOURCE_CODE = r"""
import json, sys
from pathlib import Path
try:
    import aiortc, y_py
    from adaos import build_info
    if sys.argv[2] == 'replacement':
        from adaos.apps.api.server import app
    source = build_info.runtime_source_identity()
    if Path(build_info.__file__).resolve().parent != Path(sys.argv[1]).resolve() / 'src' / 'adaos':
        raise RuntimeError('unexpected_import_root')
    if sys.version_info[:2] != (3, 11) or source.get('mode') != 'checkout':
        raise RuntimeError('unexpected_runtime_source')
    print('ADAOS_CHECKOUT_PREFLIGHT ' + json.dumps({'ok': True, 'source': source}, sort_keys=True))
except Exception as exc:
    import re, traceback
    name = getattr(exc, 'name', None)
    module = name if isinstance(name, str) and re.fullmatch(r'[a-zA-Z0-9_.]{1,160}', name) else None
    frame = traceback.extract_tb(exc.__traceback__)[-1]
    print('ADAOS_CHECKOUT_PREFLIGHT ' + json.dumps({
        'ok': False, 'error_type': type(exc).__name__, 'error_module': module,
        'error_location': f'{Path(frame.filename).name}:{frame.lineno}',
    }))
    raise SystemExit(1)
"""


@dataclass(frozen=True, slots=True)
class CheckoutRuntimeSource:
    repo_root: Path
    python: Path

    @classmethod
    def resolve(cls, repo_root: str | Path, python: str | Path) -> "CheckoutRuntimeSource":
        root = Path(repo_root).expanduser().resolve()
        interpreter = Path(python).expanduser().absolute()
        if not root.is_dir() or not interpreter.is_file():
            raise ValueError("checkout_root_or_python_unavailable")
        required = (
            "pyproject.toml", "src/adaos/apps/api/server.py", "src/adaos/apps/checkout_runner.py",
            "src/adaos/services/bootstrap.py", "src/adaos/services/skills_loader_importlib.py",
            "src/adaos/services/endpoint_router.py", "src/adaos/services/endpoint_audio.py",
            "src/adaos/services/redevice_versions.py", "src/adaos/sdk/redevice.py",
            "src/adaos/sdk/data/device_access.py", "src/adaos/sdk/data/devices.py",
            "src/adaos/sdk/io/endpoint_audio.py", "tools/install_patched_y_py.py",
        )
        for name in required:
            if not (root / name).is_file():
                raise ValueError("checkout_runtime_source_incomplete")
        try:
            git_root = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                text=True, encoding="utf-8", stderr=subprocess.DEVNULL, timeout=5,
            ).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("checkout_git_identity_unavailable") from exc
        if Path(git_root).resolve() != root:
            raise ValueError("checkout_root_not_git_root")
        return cls(root, interpreter)

    def identity(self) -> dict[str, str]:
        return {"mode": CHECKOUT_SOURCE_MODE, "repo_root": str(self.repo_root), "python": str(self.python)}

    def runtime_receipt(self, source: Mapping[str, Any]) -> dict[str, Any]:
        return {
            **self.identity(),
            "commit": source.get("commit"),
            "version": source.get("version"),
            "source_dirty": source.get("source_dirty"),
        }

    def environment(self, base: Mapping[str, str]) -> dict[str, str]:
        env = dict(base)
        for key in (
            "ADAOS_ACTIVE_CORE_SLOT", "ADAOS_ACTIVE_CORE_SLOT_DIR", "ADAOS_SLOT_REPO_ROOT",
            "ADAOS_CLI_SLOT_BOUND", "ADAOS_BUILD_VERSION", "ADAOS_GIT_COMMIT", "ADAOS_GIT_BRANCH",
            "ADAOS_BUILD_SOURCE_BRANCH", "ADAOS_RUNTIME_SLOT",
        ):
            env.pop(key, None)
        env.update({
            SOURCE_MODE_ENV: CHECKOUT_SOURCE_MODE,
            "ENV_TYPE": "dev",
            "ADAOS_SUPERVISOR_ENABLED": "1",
            "PYTHONPATH": str(self.repo_root / "src"),
            "ADAOS_RUNTIME_LAUNCH_MODE": "supervised_checkout",
            "ADAOS_SKIP_PENDING_CORE_UPDATE": "1",
            "ADAOS_DISABLE_ACTIVE_SLOT_PYTHON_REEXEC": "1",
            "ADAOS_DISABLE_ACTIVE_SLOT_ENV_APPLY": "1",
            "ADAOS_DISABLE_PREFERRED_PYTHON_REEXEC": "1",
        })
        return env

    def preflight(self, *, base_dir: Path, timeout_s: float = 60.0,
                  verify_api_import: bool = True) -> dict[str, Any]:
        """Verify the checkout and exercise API import before replacing a live owner.

        A cold start exercises the API import in the serving child. Its
        native dependency and checkout identity checks still run here.
        The running child supplies the build metadata for its boot.
        """
        started = time.perf_counter()
        resolved = self.resolve(self.repo_root, self.python)
        # A successful import alone does not establish the qualified native
        # wheel. Keep the pre-retirement integrity check on the chosen Python.
        native_started = time.perf_counter()
        try:
            native = subprocess.run(
                [str(resolved.python), "-B", str(resolved.repo_root / "tools" / "install_patched_y_py.py"), "--check"],
                cwd=resolved.repo_root, env=resolved.environment(os.environ),
                capture_output=True, timeout=30.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("checkout_native_preflight_failed") from exc
        if native.returncode:
            raise RuntimeError("checkout_native_preflight_failed; check the selected interpreter's y_py")
        native_finished = time.perf_counter()
        state_dir = Path(base_dir) / "state" / "supervisor" / "checkout-preflight"
        state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="source-", dir=state_dir) as isolated:
            env = resolved.environment(os.environ)
            env.update({
                "ADAOS_BASE_DIR": isolated,
                "ADAOS_REALTIME_ENABLE": "0",
                "ADAOS_RUNTIME_TRANSITION_ROLE": "candidate",
                "ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED": "0",
                "PYTHONDONTWRITEBYTECODE": "1",
            })
            env.pop("ADAOS_RUNTIME_INSTANCE_ID", None)
            try:
                completed = subprocess.run(
                    [str(resolved.python), "-B", "-c", _PREPARED_SOURCE_CODE, str(resolved.repo_root),
                     "replacement" if verify_api_import else "cold"],
                    cwd=resolved.repo_root, env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout_s,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError("checkout_preflight_failed") from exc
            payload: dict[str, Any] = {}
            for line in reversed(completed.stdout.splitlines()):
                if line.startswith(_PREPARED_SOURCE_MARKER):
                    try:
                        payload = json.loads(line[len(_PREPARED_SOURCE_MARKER):])
                    except (ValueError, TypeError):
                        pass
                    break
            source = payload.get("source") or {}
            if (completed.returncode != 0 or payload.get("ok") is not True
                    or source.get("mode") != CHECKOUT_SOURCE_MODE
                    or source.get("slot") is not None):
                # Report import provenance without publishing exception text
                # or any environment/credential values from the child.
                detail = ":".join(str(payload[key]) for key in ("error_type", "error_module", "error_location")
                                  if payload.get(key))
                raise RuntimeError("checkout_preflight_failed:" + (detail or "source_identity"))
            finished = time.perf_counter()
            _LOG.info(
                "checkout preflight verified api_import=%s native_ms=%.1f probe_ms=%.1f elapsed_ms=%.1f",
                verify_api_import, (native_finished - native_started) * 1000,
                (finished - native_finished) * 1000, (finished - started) * 1000,
            )
            return resolved.identity()
