"""Free-space admission and bounded cleanup; runtime storage has other owners."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from adaos.services import storage_hygiene as hygiene
from adaos.services.mutation_lock import mutation_lock

GIB = 1024**3
DEFAULT_POLICY = {
    "min_free_bytes": 8 * GIB,
    "worktree_retention_seconds": 3 * 86400,
}


def repository_guard(path: Path, *, max_entries: int = 20_000, max_seconds: float = 0.5, intent_base: Path | None = None) -> str | None:
    """Fail closed before generic deletion can detach a nested Git checkout."""
    if intent_base is not None:
        try:
            intents = _read_intents(intent_base)
            physical = path.resolve()
            for key, intent in intents.items():
                registered = Path(key)
                resolved = registered.resolve()
                previous = Path(intent.get("physical_path") or key)
                if (registered.is_relative_to(path) or path.is_relative_to(registered)
                        or resolved.is_relative_to(physical) or physical.is_relative_to(resolved)
                        or previous.is_relative_to(physical) or physical.is_relative_to(previous)):
                    return "unfinished_git_removal_requires_review"
        except (ValueError, TypeError, OSError, RuntimeError):
            return "invalid_git_removal_state"
    pending = [path]
    deadline = time.monotonic() + max_seconds
    entries = 0
    while pending:
        current = pending.pop()
        try:
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return "linked_scratch_requires_owner"
            if not stat.S_ISDIR(info.st_mode):
                continue
            # Check directly, even when enumeration order places .git last.
            if os.path.lexists(current / ".git") or ((current / "HEAD").is_file() and (current / "objects").is_dir() and (current / "refs").is_dir()):
                return "git_checkout_requires_owner"
            if current != path:
                if hygiene._active_lease(current, now=time.time()):
                    return "nested_active_lease"
                manifest = hygiene._read_json(hygiene._manifest_path(current))
                if manifest and (manifest.get("pinned") or manifest.get("status") in {"active", "running", "working", "queued", "pending"}):
                    return "nested_owner_protected"
            with os.scandir(current) as children:
                for child in children:
                    entries += 1
                    if entries > max_entries or time.monotonic() > deadline:
                        return "repository_scan_incomplete"
                    if child.is_dir(follow_symlinks=False) or child.is_symlink():
                        pending.append(Path(child.path))
        except OSError:
            return "repository_scan_error"
    return None


def _policy(workspace: Path) -> dict[str, int]:
    path = workspace / ".github" / "workspace-storage.json"
    result = dict(DEFAULT_POLICY)
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw.get("schema") != "adaos.workspace.storage_policy.v1":
            raise ValueError("unsupported workspace storage policy")
        for key in result:
            value = raw.get(key, result[key])
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"invalid workspace storage policy: {key}")
            result[key] = value
    return result


def _git(repository: Path, *args: str, timeout: float = 5) -> str:
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(repository), *args],
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    if result.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])} failed ({result.returncode})")
    return result.stdout


def _repositories(workspace: Path) -> list[Path]:
    paths = [workspace, workspace / "docs-development", workspace / "docs-stable"]
    modules = workspace / ".gitmodules"
    if modules.is_file():
        import configparser

        config = configparser.ConfigParser(interpolation=None)
        config.read(modules, encoding="utf-8")
        paths.extend(workspace / config[section]["path"] for section in config.sections() if "path" in config[section])
    return sorted({path.resolve() for path in paths if (path / ".git").exists() and path.resolve().is_relative_to(workspace)})


def _worktree_scratch_roots(workspace: Path, base: Path | None = None) -> tuple[Path, Path | None]:
    """Admit the scratch-root alias only with its committed relocation receipt."""
    logical = workspace / ".tmp"
    state_base = base or workspace / ".adaos"
    spec = next(spec for spec in hygiene.STORAGE_CATALOG if spec.id == "repository_temp")
    try:
        physical = logical.resolve()
        if hygiene._spec_path(spec, workspace, state_base) != physical:
            return logical, None
    except (ValueError, TypeError, KeyError, OSError, RuntimeError):
        return logical, None
    if physical == logical:
        return logical, physical
    receipt = hygiene._external_storage_root(physical, workspace, state_base)
    if receipt and receipt[0] == physical and receipt[1] == Path(".tmp"):
        try:
            if str(physical.stat().st_dev) == str(receipt[2]["active_volume_id"]):
                return logical, physical
        except OSError:
            pass
    return logical, None


def _worktrees(workspace: Path, base: Path | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    records, errors = [], []
    scratch, physical = _worktree_scratch_roots(workspace, base)
    deadline = time.monotonic() + 10
    for repository in _repositories(workspace):
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                errors.append("worktree_inventory_time_budget")
                break
            output = _git(repository, "worktree", "list", "--porcelain", "-z", timeout=min(5, remaining))
            record: dict[str, Any] = {}
            for token in output.split("\0"):
                if not token:
                    if record:
                        # Keep Git's registered alias: relocated tasks remain
                        # worktrees even when their physical data is external.
                        path = Path(record["path"]).absolute()
                        if ((path.is_relative_to(scratch) and path != scratch)
                                or (physical is not None and path.is_relative_to(physical) and path != physical)):
                            records.append({**record, "path": str(path), "repository": str(repository)})
                    record = {}
                    continue
                key, _, value = token.partition(" ")
                record["path" if key == "worktree" else key] = value or True
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{repository.relative_to(workspace).as_posix()}: {type(exc).__name__}")
    return records, errors


def _scratch_locations(root: Path) -> list[Path]:
    """Read declared volume locations without enumerating storage contents."""
    locations = [root.resolve()]
    placement_path = root / ".adaos-scratch-placements.json"
    if not placement_path.exists():
        return locations
    record = json.loads(placement_path.read_text(encoding="utf-8"))
    if record.get("schema") != "adaos.workspace.scratch_placements.v1" or not isinstance(record.get("roots"), dict):
        raise ValueError("invalid scratch placement record")
    for name, target in record["roots"].items():
        if not name or Path(name).name != name or name in {".", ".."} or not isinstance(target, str) or not Path(target).is_absolute():
            raise ValueError("invalid scratch placement")
        physical = Path(target).resolve(strict=True)
        alias = root / name
        info = alias.lstat()
        if not (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400) or alias.resolve(strict=True) != physical:
            raise ValueError("scratch placement identity changed")
        if not (physical.is_dir() or physical.is_file()):
            raise ValueError("scratch volume unavailable")
        locations.append(physical)
    return locations


def inspect_workspace_storage(workspace_root: Path, *, reserve_bytes: int = 0) -> dict[str, Any]:
    """Check volume capacity only; content size and worktree count are unlimited."""
    workspace = Path(workspace_root).resolve()
    policy = _policy(workspace)
    disk = shutil.disk_usage(workspace)
    reserve = max(0, int(reserve_bytes))
    reasons = []
    placement_disks = []
    observed_volumes = set()
    try:
        locations = _scratch_locations(workspace / '.tmp')
    except (OSError, ValueError, TypeError):
        locations = []
        reasons.append('scratch_volume_unavailable')
    for location in locations:
        try:
            existing = location
            while not existing.exists() and existing != existing.parent:
                existing = existing.parent
            volume_id = existing.stat().st_dev
            if volume_id in observed_volumes:
                continue
            observed_volumes.add(volume_id)
            capacity = shutil.disk_usage(existing if existing.is_dir() else existing.parent)
            placement_disks.append({"path": str(location), "free_bytes": capacity.free})
            if capacity.free - reserve < policy["min_free_bytes"] and "scratch_free_space_reserve" not in reasons:
                reasons.append("scratch_free_space_reserve")
        except OSError:
            if "scratch_volume_unavailable" not in reasons:
                reasons.append("scratch_volume_unavailable")
    if disk.free - reserve < policy["min_free_bytes"]:
        reasons.append("free_space_reserve")
    return {
        "schema": "adaos.workspace.storage_report.v1", "ok": not reasons,
        "workspace_root": str(workspace), "generated_at": hygiene._utc_now(),
        "policy": policy, "disk_free_bytes": disk.free, "reserved_bytes": reserve,
        "scratch_disks": placement_disks,
        "admission": "blocked" if reasons else "allowed", "reasons": reasons,
        "checks": ["free_space"],
    }


def _worktree_decision(record: dict[str, Any], workspace: Path, base: Path, policy: dict[str, int], now: float) -> str:
    path = Path(record["path"])
    logical, scratch = _worktree_scratch_roots(workspace, base)
    if scratch is None:
        return "unsafe_worktree_path"
    if path.is_relative_to(logical) and path != logical:
        resolved = scratch / path.relative_to(logical)
    elif path.is_relative_to(scratch) and path != scratch:
        resolved = scratch / path.relative_to(scratch)
    else:
        return "unsafe_worktree_path"
    # Only the registered root may be relocated. A nested junction/symlink
    # remains protected even when its target is on the same scratch volume.
    try:
        if path.resolve() != resolved or resolved.resolve() != resolved:
            return "unsafe_worktree_path"
    except (OSError, RuntimeError):
        return "unsafe_worktree_path"
    if not path.exists():
        return "missing_registration_requires_review"
    if "locked" in record:
        return "git_worktree_locked"
    intents = _read_intents(base)
    if (intents.get(str(path)) or intents.get(str(resolved))
            or any(intent.get("physical_path") == str(resolved) for intent in intents.values())):
        return "unfinished_git_removal_requires_review"
    pins = hygiene._load_pins(base)
    manifest = None
    # Worktree ownership is declared on its task directory, outside the checkout.
    # A manifest inside a checkout would itself be an untracked source file.
    for parent in (resolved, *resolved.parents):
        if parent == scratch:
            break
        if hygiene._pin_for(parent, workspace=workspace, pins=pins, base=base):
            return "pinned"
        if hygiene._active_lease(parent, now=now):
            return "active_lease"
        entry = hygiene._read_json(hygiene._manifest_path(parent))
        if entry:
            if entry.get("pinned") or entry.get("status") != "complete":
                return "owner_not_complete"
            if entry.get("schema") != hygiene.MANIFEST_SCHEMA:
                return "invalid_manifest"
            if manifest is None and parent != resolved:
                manifest = entry
    if manifest is None:
        return "unmanaged_worktree"
    finished = hygiene._parse_timestamp(manifest.get("completed_at") or manifest.get("updated_at"))
    try:
        retention = max(policy["worktree_retention_seconds"], int(manifest.get("retain_seconds") or 0))
    except (ValueError, TypeError):
        return "invalid_retention"
    if finished is None or now - finished < retention:
        return "within_retention"
    try:
        if _git(path, "rev-parse", "HEAD").strip() != record["HEAD"]:
            return "head_changed"
        if _git(path, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none").strip():
            return "dirty_worktree"
        # No fetch and no trust in an arbitrary feature remote: only admitted main.
        _git(path, "merge-base", "--is-ancestor", record["HEAD"], "refs/remotes/origin/main")
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return "main_reachability_unconfirmed"
    return "eligible"


def _read_intents(base: Path) -> dict[str, Any]:
    path = base / "state/maintenance/worktree-removal-intents.json"
    if not path.exists():
        return {}
    payload = hygiene._read_json(path)
    if (not payload or payload.get("schema") != "adaos.workspace.worktree_intents.v1"
            or not isinstance(payload.get("intents"), dict)
            or any(not isinstance(item, dict) for item in payload["intents"].values())):
        raise ValueError("invalid worktree removal intent state; operator review required")
    return payload["intents"]


def _write_intent(base: Path, record: dict[str, Any], *, clear: bool = False) -> None:
    intents = _read_intents(base)
    if clear:
        intents.pop(record["path"], None)
    else:
        intents[record["path"]] = {
            "repository": record["repository"], "HEAD": record["HEAD"],
            "physical_path": str(Path(record["path"]).resolve()), "started_at": hygiene._utc_now(),
        }
    hygiene._atomic_write_json(base / "state/maintenance/worktree-removal-intents.json", {"schema": "adaos.workspace.worktree_intents.v1", "intents": intents})


def plan_workspace_worktrees(workspace_root: Path, *, base_dir: Path | None = None, now: float | None = None) -> dict[str, Any]:
    workspace, base = hygiene._resolve_roots(workspace_root=workspace_root, base_dir=base_dir)
    records, errors = _worktrees(workspace, base)
    policy = _policy(workspace)
    current = time.time() if now is None else now
    deadline = time.monotonic() + 10
    for record in records:
        record["reason"] = _worktree_decision(record, workspace, base, policy, current) if time.monotonic() < deadline else "inspection_budget_exhausted"
    return {"ok": not errors, "worktrees": records, "inventory_errors": errors, "eligible_count": sum(record["reason"] == "eligible" for record in records)}


def maintain_workspace_storage(workspace_root: Path, *, apply: bool = False, base_dir: Path | None = None) -> dict[str, Any]:
    """Periodic, managed-only cleanup. Legacy directories always require adoption."""
    workspace, base = hygiene._resolve_roots(workspace_root=workspace_root, base_dir=base_dir)
    if apply:
        with mutation_lock(base / "state/maintenance/workspace.lock", timeout_s=0.2):
            return _maintain_workspace_storage(workspace, apply=True, base_dir=base)
    return _maintain_workspace_storage(workspace, base_dir=base)


def _maintain_workspace_storage(workspace_root: Path, *, apply: bool = False, base_dir: Path | None = None) -> dict[str, Any]:
    workspace, base = hygiene._resolve_roots(workspace_root=workspace_root, base_dir=base_dir)
    plan = plan_workspace_worktrees(workspace, base_dir=base)
    removed = []
    if apply and plan["ok"]:
        policy = _policy(workspace)
        deadline = time.monotonic() + 10
        for record in plan["worktrees"]:
            if record["reason"] != "eligible" or time.monotonic() >= deadline:
                continue
            # Check the registration again as well as HEAD, dirty state and leases.
            fresh, errors = _worktrees(workspace, base)
            current = next((item for item in fresh if item["path"] == record["path"] and item["repository"] == record["repository"]), None)
            if errors or current is None or current.get("HEAD") != record["HEAD"]:
                removed.append({"path": record["path"], "status": "registration_changed"})
                continue
            reason = _worktree_decision(current, workspace, base, policy, time.time())
            if reason != "eligible":
                removed.append({"path": record["path"], "status": reason})
                continue
            try:
                # Persist before mutation: a timeout/crash may leave a partial removal.
                # Such an attempt is held for review rather than blindly repeated.
                _write_intent(base, record)
                _git(Path(record["repository"]), "worktree", "remove", "--", record["path"], timeout=30)
                _write_intent(base, record, clear=True)
                removed.append({"path": record["path"], "status": "removed"})
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                removed.append({"path": record["path"], "status": "blocked", "error": type(exc).__name__})
    scratch_plan = hygiene.plan_storage_cleanup(workspace_root=workspace, base_dir=base, persist=False, spec_ids={"repository_temp"})
    # This routine owns only repository scratch, never runtime, evidence or recovery.
    candidates = []
    scratch_skipped = dict(scratch_plan["skipped_counts"])
    for item in scratch_plan["candidates"]:
        if item["spec_id"] != "repository_temp":
            continue
        manifest = hygiene._read_json(hygiene._manifest_path(Path(item["path"]))) or {}
        if manifest.get("schema") != hygiene.MANIFEST_SCHEMA or manifest.get("status") != "complete":
            scratch_skipped["owner_not_complete"] = scratch_skipped.get("owner_not_complete", 0) + 1
            continue
        candidates.append({**item, "required_manifest_status": "complete"})
    cleanup = None
    resumed = []
    if apply and candidates:
        exact = hygiene.create_storage_cleanup_plan(candidates, workspace_root=workspace, base_dir=base, source="workspace_storage")
        cleanup = hygiene.apply_storage_cleanup_plan(exact["plan_digest"], workspace_root=workspace, base_dir=base, max_entries=10_000, max_seconds=2)
    # Resume only jobs issued by this routine; unrelated owners have their own budgets.
    if apply:
        jobs = hygiene.list_storage_cleanup_jobs(workspace_root=workspace, base_dir=base)
        deadline = time.monotonic() + 2
        for job in jobs["jobs"]:
            if job["status"] not in {"pending", "running"} or time.monotonic() >= deadline:
                continue
            stored = hygiene._read_json(base / "state/maintenance/plans" / f"{job['plan_digest']}.json") or {}
            if stored.get("source") == "workspace_storage":
                result = hygiene.resume_storage_cleanup(job["job_id"], workspace_root=workspace, base_dir=base, max_entries=10_000, max_seconds=max(0.05, deadline - time.monotonic()))
                resumed.append({"job_id": result["job_id"], "status": result["status"]})
    report = inspect_workspace_storage(workspace)
    unfinished = _read_intents(base)
    result = {
        "schema": "adaos.workspace.maintenance.v1", "ok": plan["ok"] and not unfinished and not any(item["status"] in {"blocked", "error"} for item in [*removed, *resumed, *([cleanup] if cleanup else [])]),
        "dry_run": not apply, "report": report, "worktree_plan": plan, "worktree_results": removed,
        "scratch_candidates": candidates, "scratch_skipped": scratch_skipped, "cleanup_job": cleanup, "resumed_jobs": resumed, "unfinished_git_removals": unfinished,
    }
    if apply:
        # Bounded receipt storage: replace latest, keep no ever-growing log history.
        hygiene._atomic_write_json(base / "state/maintenance/workspace-latest.json", result)
    return result
