"""Admission of independently selected realtime implementations.

Transport selection is not an authority transfer. In particular, Python
sidecar bootstrap must not strand a committed Go-owned Yjs room, including
when its old allowlist has already been removed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Mapping

from adaos.services.env_policy import truthy
from adaos.services.runtime_dotenv import runtime_dotenv_overrides


def validate_realtime_profile(
    implementation: str, *, base_dir: Path, env: Mapping[str, str],
) -> str:
    mode = str(implementation or "python").strip().lower()
    if mode not in {"python", "go"}:
        raise ValueError("Realtime implementation must be python or go")
    if mode == "go":
        return mode
    if truthy(env.get("ADAOS_YJS_SIDECAR_SHADOW_ENABLE"), default=False) or str(
        env.get("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES") or ""
    ).strip():
        raise ValueError("Python sidecar requires the Go Yjs shadow/authority profile to be retired")

    state = Path(base_dir).resolve() / "state"
    try:
        handoff_pending = (state / "supervisor/yjs-authority-handoff.json").exists()
    except OSError:
        raise ValueError("Cannot verify persisted Yjs authority handoff") from None
    if handoff_pending:
        raise ValueError("Complete the pending Yjs authority handoff before changing sidecars")
    # Inspect only the versioned ownership records, never snapshots/journals.
    # Keep an explicitly configured storage root in scope during a handoff.
    roots = {state / "yjs-shadow"}
    configured_root = str(env.get("ADAOS_YJS_SIDECAR_SHADOW_STORAGE_DIR") or "").strip()
    if configured_root:
        roots.add(Path(configured_root).expanduser().resolve())
    for root in roots:
        try:
            rooms = list(root.iterdir())
        except FileNotFoundError:
            continue
        except OSError:
            raise ValueError("Cannot verify persisted Yjs authority storage") from None
        for room in rooms:
            if not re.fullmatch("[0-9a-f]{64}", room.name):
                continue
            try:
                with (room / "owner.v1.json").open("rb") as handle:
                    raw = handle.read(16 * 1024 + 1)
            except FileNotFoundError:
                # Shadow-only rooms have no committed authority record.
                continue
            except OSError:
                raise ValueError("Cannot verify persisted Yjs authority record") from None
            try:
                record = json.loads(raw)
                valid = (
                    len(raw) <= 16 * 1024
                    and record["schema"] == "adaosd.yjs.authority.v1"
                    and hashlib.sha256(record["webspace_id"].encode("utf-8")).hexdigest() == room.name
                    and type(record["generation"]) is int and record["generation"] > 0
                    and isinstance(record["fence_token"], str) and bool(record["fence_token"])
                    and record["owner"] == "python" and record["state"] == "stable"
                )
            except (ValueError, KeyError, TypeError, AttributeError):
                valid = False
            if not valid:
                raise ValueError("Persisted Yjs authority is not confirmed stable on Python; handoff required")
    return mode


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--implementation", choices=("python", "go"))
    parser.add_argument("--base-dir", required=True, type=Path)
    parser.add_argument("--dotenv", required=True, type=Path)
    args = parser.parse_args()
    env = {**os.environ, **runtime_dotenv_overrides(args.dotenv)}
    try:
        validate_realtime_profile(
            args.implementation or env.get("ADAOS_REALTIME_IMPLEMENTATION") or "python",
            base_dir=args.base_dir, env=env,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
