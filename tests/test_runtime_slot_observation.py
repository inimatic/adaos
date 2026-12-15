"""Current runtime status and exact execution share the native slot owner."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.domain.invocation import InvocationAdmissionError
from adaos.services.applications.invocation_execution import _active_manifest
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.skill.manager import SkillManager
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
from adaos.services.skill import runtime_slot_observation as native


@pytest.fixture
def world(tmp_path):
    manager = SkillManager.__new__(SkillManager)
    manager.ctx = SimpleNamespace(paths=SimpleNamespace(
        skills_dir=lambda: tmp_path / "installed",
        dev_skills_dir=lambda: tmp_path / "dev",
    ))
    env = manager._runtime_env("worker")
    env.prepare_version("1.0.0")
    slots = {}
    metadata = env.read_version_metadata("1.0.0")
    for slot in ("A", "B"):
        paths = env.build_slot_paths("1.0.0", slot)
        source = paths.src_dir / "skills" / "worker"
        source.mkdir(parents=True)
        (source / "skill.yaml").write_text("name: worker\nversion: 1.0.0\n", encoding="utf-8")
        manifest = {
            "name": "worker", "version": "1.0.0", "slot": slot, "source": str(source),
            "default_tool": "read", "tools": {"read": {"module": "worker", "callable": "read"}},
        }
        atomic_write_json(paths.resolved_manifest, manifest)
        metadata.setdefault("slots", {})[slot] = {
            "version": "1.0.0", "resolved_manifest": str(paths.resolved_manifest),
            "package_digest": "sha256:" + slot.lower() * 64,
            "package_manifest_digest": "sha256:" + "c" * 64,
            "tests": {"case": "passed"}, "lifecycle": {"healthcheck": {"ok": True}},
        }
        slots[slot] = paths
    metadata["history"] = {"last_install_slot": "B", "last_install_version": "1.0.0"}
    env.write_version_metadata("1.0.0", metadata)
    env.set_active_slot("1.0.0", "A")
    env.record_active_selection("1.0.0", "A")
    return SimpleNamespace(manager=manager, env=env, slots=slots)


def test_diagnostic_and_exact_current_decode_one_native_metadata_and_manifest(world, monkeypatch):
    manager, env = world.manager, world.env
    observed = []
    original = Path.open
    addressed = {
        env.metadata_path("1.0.0"), world.slots["A"].resolved_manifest,
        world.slots["B"].resolved_manifest,
    }

    def counted(path, *args, **kwargs):
        if path in addressed:
            observed.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counted)
    diagnostic = manager.runtime_status("worker")
    assert diagnostic["ready"] and diagnostic["recoverable_slot"] == "B"
    assert diagnostic["default_tool"] == "read"
    assert observed.count(env.metadata_path("1.0.0")) == 1
    assert observed.count(world.slots["A"].resolved_manifest) == 1
    assert observed.count(world.slots["B"].resolved_manifest) == 1
    observed.clear()
    exact, manifest = _active_manifest(manager, "worker")
    assert exact == {**diagnostic, "recoverable_slot": None}
    assert manifest["slot"] == "A"
    assert observed.count(env.metadata_path("1.0.0")) == 1
    assert observed.count(world.slots["A"].resolved_manifest) == 1
    assert world.slots["B"].resolved_manifest not in observed
    manifest["tools"].clear()
    assert _active_manifest(manager, "worker")[1]["tools"]


def test_existing_diagnostic_pending_quarantine_and_deactivation_shape(world):
    manager, env = world.manager, world.env
    metadata = env.read_version_metadata("1.0.0")
    metadata["slots"]["A"]["quarantine"] = {"quarantined": True}
    env.write_version_metadata("1.0.0", metadata)
    status = manager.runtime_status("worker")
    assert status["ready"] is True and status["active_selection_valid"] is False
    assert status["active_selection_reason"] == "quarantined_runtime"
    assert status["default_tool"] == "read" and status["recoverable_slot"] == "B"
    env.write_deactivation({"deactivated": True, "version": "1.0.0", "slot": "B"})
    assert manager.runtime_status("worker")["recoverable_slot"] is None
    world.slots["A"].resolved_manifest.unlink()
    status = manager.runtime_status("worker")
    assert not status["ready"] and status["pending_slot"] == "B"
    assert status["pending_version"] == "1.0.0"


@pytest.mark.parametrize("marker", ["version", "slot", "conflicting_selection", "invalid_owner"])
def test_exact_execution_refuses_unprepared_or_conflicting_native_selection(world, marker, monkeypatch):
    env = world.env
    if marker == "version":
        env.active_version_marker().unlink()
    elif marker == "slot":
        env.active_marker("1.0.0").write_text("invalid", encoding="utf-8")
    elif marker == "conflicting_selection":
        env.record_active_selection("1.0.0", "B")
    else:
        env.deactivation_marker().write_text("not JSON", encoding="utf-8")
    monkeypatch.setattr(SkillRuntimeEnvironment, "list_versions",
                        lambda _self: pytest.fail("exact current read discovered version history"))
    with pytest.raises(InvocationAdmissionError, match="active_runtime_unavailable"):
        _active_manifest(world.manager, "worker")


def test_explicit_legacy_markers_without_optional_selection_record_remain_exact(world):
    world.env.current_selection_marker().unlink()
    status, manifest = _active_manifest(world.manager, "worker")
    assert status["active_slot"] == manifest["slot"] == "A"


def test_current_source_presence_does_not_list_the_slot_tree(world, monkeypatch):
    skill_dir = world.slots["A"].src_dir / "skills" / "worker"
    original = Path.iterdir

    def reject_listing(path):
        if path == skill_dir:
            pytest.fail("the runtime only needs to see one source entry")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", reject_listing)
    assert _active_manifest(world.manager, "worker")[0]["ready"]
    (skill_dir / "skill.yaml").unlink()
    status, manifest = world.manager.observe_active_runtime("worker")
    assert status["active_selection_reason"] == "skill_source_missing"
    assert not status["ready"] and manifest == {}


def test_changed_native_owner_commit_inside_read_is_not_current(world, monkeypatch):
    path = world.env.metadata_path("1.0.0")
    original = native.read_atomic_json
    replaced = False

    def read_then_commit(selected):
        nonlocal replaced
        result = original(selected)
        if selected == path:
            replaced = True
            # Actual native replacement, even same content, cannot certify a
            # mixed current execution cut.
            world.env.write_version_metadata("1.0.0", result)
        return result

    monkeypatch.setattr(native, "read_atomic_json", read_then_commit)
    with pytest.raises(RuntimeError, match="active_runtime_observation_changed"):
        world.manager.observe_active_runtime("worker")
    assert replaced


def test_exact_current_manifest_bound_and_corrupt_document_are_not_diagnostic_fallback(world, monkeypatch):
    path = world.slots["A"].resolved_manifest
    monkeypatch.setattr(native, "MAX_RESOLVED_RUNTIME_MANIFEST_BYTES", 12)
    with pytest.raises(RuntimeError, match="active_runtime_manifest_too_large"):
        world.manager.observe_active_runtime("worker")
    monkeypatch.setattr(native, "MAX_RESOLVED_RUNTIME_MANIFEST_BYTES", 8 * 1024 * 1024)
    path.write_text("{not JSON", encoding="utf-8")
    assert world.manager.runtime_status("worker")["default_tool"] is None
    with pytest.raises(InvocationAdmissionError, match="active_runtime_unavailable"):
        _active_manifest(world.manager, "worker")
