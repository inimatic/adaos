"""One native A/B runtime observation, with a current-only execution profile.

The existing markers, bucket metadata and resolved manifest remain the owners.
Diagnostics may inspect an alternate slot; exact execution never needs to
read it or discover a missing active selection from version history.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping

from adaos.services.artifact_pipeline.storage import atomic_json_file_identity, read_atomic_json
from .runtime_env import SkillRuntimeEnvironment


MAX_RESOLVED_RUNTIME_MANIFEST_BYTES = 8 * 1024 * 1024


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def runtime_activation_blocker(slot_metadata: Mapping[str, Any]) -> str | None:
    """Interpret the lifecycle health check recorded by the slot owner."""
    lifecycle = _mapping(slot_metadata.get("lifecycle"))
    healthcheck = _mapping(lifecycle.get("healthcheck"))
    stage = healthcheck.get("stage")
    if stage == "prepare" or (stage == "activate" and healthcheck.get("pending") is True):
        return "runtime_activation_pending"
    if stage == "activate" and healthcheck.get("ok") is not True:
        return "runtime_activation_failed"
    return None


def _legacy_manifest(path: Path) -> dict[str, Any]:
    # Preserve the diagnostic profile's historical treatment of a malformed
    # document. The exact execution profile below never accepts this fallback.
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _has_source_entries(path: Path) -> bool:
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is not None
    except (FileNotFoundError, NotADirectoryError):
        return False


@dataclass(frozen=True, slots=True)
class SlotObservation:
    evidence: dict[str, Any]
    manifest: dict[str, Any]
    ready: bool


def observe_slot(
    env: SkillRuntimeEnvironment, name: str, version: str, slot: str,
    metadata: Mapping[str, Any], *,
    read_manifest: Callable[[Path], dict[str, Any]] = _legacy_manifest,
    inspect_quarantined_manifest: bool = False,
    observe_source: Callable[[Path], None] | None = None,
    require_activation: bool = False,
) -> SlotObservation:
    paths = env.build_slot_paths(version, slot)
    slot_meta = _mapping(_mapping(metadata.get("slots")).get(slot))
    manifest_path = Path(slot_meta.get("resolved_manifest") or paths.resolved_manifest)
    source_root = paths.src_dir / "skills" / name
    if observe_source is not None:
        observe_source(source_root)
    manifest_present = manifest_path.is_file()
    source_present = _has_source_entries(source_root)
    prepared = manifest_present and source_present
    activation_blocker = runtime_activation_blocker(slot_meta) if prepared and require_activation else None
    ready = prepared and activation_blocker is None
    quarantined = bool(_mapping(slot_meta.get("quarantine")).get("quarantined"))
    manifest = read_manifest(manifest_path) if ready and (not quarantined or inspect_quarantined_manifest) else {}
    if quarantined:
        reason = "quarantined_runtime"
    elif not manifest_present:
        reason = "resolved_manifest_missing"
    elif not source_present:
        reason = "skill_source_missing"
    elif activation_blocker:
        reason = activation_blocker
    else:
        manifest_name = str(manifest.get("name") or "").strip()
        manifest_version = str(manifest.get("version") or "").strip()
        if manifest_name and manifest_name != name:
            reason = "manifest_skill_mismatch"
        elif manifest_version and manifest_version != version:
            reason = "manifest_version_mismatch"
        else:
            reason = "ready"
    return SlotObservation({
        "valid": reason == "ready", "reason": reason, "version": version, "slot": slot,
        "resolved_manifest": str(manifest_path), "skill_source_root": str(source_root),
    }, manifest, ready)


@dataclass(frozen=True, slots=True)
class NativeRuntimeObservation:
    version: str
    active_slot: str
    metadata: dict[str, Any]
    deactivation: dict[str, Any]
    active: SlotObservation
    alternate: SlotObservation | None


def observe_runtime(env: SkillRuntimeEnvironment, name: str, *, current_only: bool = False) -> NativeRuntimeObservation:
    """Read one owner cut; the execution profile refuses incomplete/changed cuts."""
    stamps: dict[Path, tuple[int, int, int, int, int] | None] = {}

    def identity(path: Path):
        try:
            return atomic_json_file_identity(path)
        except FileNotFoundError:
            return None

    def capture(path: Path, *, required: bool = True):
        stamp = identity(path)
        if required and stamp is None:
            raise RuntimeError("active_runtime_owner_unavailable")
        stamps[path] = stamp
        return stamp

    def read_owner(path: Path, *, required: bool = True) -> dict[str, Any]:
        if capture(path, required=required) is None:
            return {}
        value = read_atomic_json(path)
        if not isinstance(value, dict):
            raise RuntimeError("active_runtime_owner_invalid")
        return value

    def read_manifest(path: Path) -> dict[str, Any]:
        stamp = capture(path)
        if stamp[-1] > MAX_RESOLVED_RUNTIME_MANIFEST_BYTES:
            raise RuntimeError("active_runtime_manifest_too_large")
        with path.open("rb") as stream:
            raw = stream.read(MAX_RESOLVED_RUNTIME_MANIFEST_BYTES + 1)
        if len(raw) > MAX_RESOLVED_RUNTIME_MANIFEST_BYTES:
            raise RuntimeError("active_runtime_manifest_too_large")
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError("active_runtime_owner_invalid")
        return value

    if current_only:
        version_marker = env.active_version_marker()
        capture(version_marker)
        version = version_marker.read_text(encoding="utf-8").strip()
        if not version:
            raise RuntimeError("active_runtime_not_selected")
        slot_marker = env.active_marker(version)
        capture(slot_marker)
        slot = slot_marker.read_text(encoding="utf-8").strip().upper()
        if slot not in {"A", "B"}:
            raise RuntimeError("active_runtime_not_selected")
        # Older engaged slots may have only the two explicit active markers.
        # A present native selection record must agree with them.
        selection_path = env.current_selection_marker()
        selection = read_owner(selection_path, required=False)
        if stamps[selection_path] is not None and (
            selection.get("version") != version or selection.get("slot") != slot
            or selection.get("runtime_bucket") not in (None, env.runtime_bucket(version))
        ):
            raise RuntimeError("active_runtime_selection_changed")
        metadata = read_owner(env.metadata_path(version))
        deactivation = read_owner(env.deactivation_marker(), required=False)
        active = observe_slot(env, name, version, slot, metadata, read_manifest=read_manifest,
                              observe_source=lambda path: capture(path, required=False), require_activation=True)
        # A newer activation (including an atomic same-size replacement) or
        # deactivation cannot be certified by a mixed marker/manifest read.
        if any(identity(path) != stamp for path, stamp in stamps.items()):
            raise RuntimeError("active_runtime_observation_changed")
        return NativeRuntimeObservation(version, slot, metadata, deactivation, active, None)

    version = env.resolve_active_version()
    if not version:
        raise RuntimeError("no versions installed")
    slot = env.read_active_slot(version)
    metadata = env.read_version_metadata(version)
    active = observe_slot(env, name, version, slot, metadata, inspect_quarantined_manifest=True,
                          require_activation=True)
    alternate = observe_slot(env, name, version, "B" if slot == "A" else "A", metadata)
    return NativeRuntimeObservation(version, slot, metadata, env.read_deactivation(), active, alternate)
