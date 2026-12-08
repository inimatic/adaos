"""The Supervisor's checkout-runtime child (no process/transport ownership)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import socket

if __name__ == "__main__":
    from adaos.services.runtime_boot_progress import publish_runtime_boot_phase

    publish_runtime_boot_phase("entrypoint")

import uvicorn


def _assert_bind_free(host: str, port: int) -> None:
    # A child must never retire/adopt/force-stop another listener. The common
    # supervisor has already fenced the old owner before this launch.
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as connection:
        connection.bind((host, port))


def run(host: str, port: int, *, isolated: bool = False) -> None:
    from adaos.apps.supervisor_runtime.source import checkout_mode

    if isolated:
        if not os.getenv("ADAOS_BASE_DIR") or os.getenv("ADAOS_SUPERVISOR_ENABLED") == "1":
            raise RuntimeError("explicit_isolated_runtime_base_required")
        base = Path(os.environ["ADAOS_BASE_DIR"]).resolve()
        if base.exists() and (not base.is_dir() or any(base.iterdir())):
            raise RuntimeError("isolated_runtime_requires_new_empty_base")
        os.environ["ADAOS_REALTIME_ENABLE"] = "0"
        os.environ["ADAOS_SUPERVISOR_SOURCE_MODE"] = "checkout"
        os.environ["ADAOS_SKIP_PENDING_CORE_UPDATE"] = "1"
        os.environ["ADAOS_RUNTIME_LAUNCH_MODE"] = "isolated_test"
    elif not (checkout_mode() and os.getenv("ADAOS_SUPERVISOR_ENABLED") == "1"
              and os.getenv("ADAOS_RUNTIME_INSTANCE_ID")):
        raise RuntimeError("checkout_child_requires_supervisor_identity")

    _assert_bind_free(host, port)
    from adaos.services.runtime_boot_progress import publish_runtime_boot_phase

    if not isolated:
        publish_runtime_boot_phase("context")
    from adaos.apps.bootstrap import init_ctx
    from adaos.apps.cli.commands.api import (
        _advertise_base, _cleanup_pidfile, _configure_runtime_endpoint_env,
        _pidfile_path, _uvicorn_loop_mode, _write_pidfile,
    )
    from adaos.services.node_config import load_config, save_config
    from adaos.services.runtime_topology import runtime_graceful_shutdown_timeout_sec
    from adaos.services.runtime_memory_profile import (
        RuntimeMemoryProfileSession, finish_active_runtime_memory_profile,
        register_active_runtime_memory_profile,
    )
    from adaos.apps.autostart_runner import (
        _install_runtime_profile_signal_handlers, _runtime_profile_mode,
        _runtime_profile_session_id, _runtime_profile_trigger,
    )

    mode = "isolated_test" if isolated else "supervised_checkout"
    advertised = _advertise_base(host, port)
    _configure_runtime_endpoint_env(advertised_base=advertised, launch_mode=mode)
    os.environ.setdefault("ADAOS_RUNTIME_BACKGROUND_BOOT", "1")
    init_ctx()
    from adaos.apps.api.server import app

    pidfile = _pidfile_path(host, port)
    _write_pidfile(pidfile, host=host, port=port, advertised_base=advertised, owner=mode)
    try:
        conf = load_config()
        if str(getattr(conf, "role", "")).lower() == "hub" and conf.local_api_url != advertised:
            conf.local_api_url = advertised
            save_config(conf)
        profile = RuntimeMemoryProfileSession(
            profile_mode=_runtime_profile_mode(), session_id=_runtime_profile_session_id(),
            profile_trigger=_runtime_profile_trigger(),
        )
        profile.start()
        register_active_runtime_memory_profile(profile)
        restore_handlers = _install_runtime_profile_signal_handlers(profile)
        try:
            if not isolated:
                publish_runtime_boot_phase("api_start")
            uvicorn.run(
                app, host=host, port=port, loop=_uvicorn_loop_mode(), reload=False,
                workers=1, access_log=False, log_config=None, ws_per_message_deflate=False,
                timeout_graceful_shutdown=runtime_graceful_shutdown_timeout_sec(),
            )
        finally:
            restore_handlers()
            finish_active_runtime_memory_profile()
            register_active_runtime_memory_profile(None)
    finally:
        _cleanup_pidfile(pidfile)


def main() -> None:
    parser = argparse.ArgumentParser(description="Supervisor-owned checkout runtime")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8777)
    parser.add_argument("--isolated", action="store_true")
    args = parser.parse_args()
    if not args.isolated:
        from adaos.services.process_resource_policy import ensure_protected_process_priority

        ensure_protected_process_priority("core")
    run(args.host, args.port, isolated=args.isolated)


if __name__ == "__main__":
    main()
