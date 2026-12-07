from __future__ import annotations

import hashlib
import json

import pytest

from adaos.services.realtime_profile import validate_realtime_profile


def _owner_record(base, *, owner="python", state="stable"):
    room = base / "state/yjs-shadow" / hashlib.sha256(b"desktop").hexdigest()
    room.mkdir(parents=True)
    record = room / "owner.v1.json"
    record.write_text(json.dumps({
        "schema": "adaosd.yjs.authority.v1", "webspace_id": "desktop",
        "generation": 2, "fence_token": "fixture", "owner": owner, "state": state,
    }), encoding="utf-8")
    return record


@pytest.mark.parametrize("implementation", ["python", "go"])
def test_fresh_transport_profile_is_independent_of_core(tmp_path, implementation):
    assert validate_realtime_profile(implementation, base_dir=tmp_path, env={}) == implementation
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("env", [
    {"ADAOS_YJS_SIDECAR_SHADOW_ENABLE": "1"},
    {"ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES": "desktop"},
])
def test_python_refuses_enabled_go_yjs_profile(tmp_path, env):
    with pytest.raises(ValueError, match="Yjs shadow/authority"):
        validate_realtime_profile("python", base_dir=tmp_path, env=env)
    assert validate_realtime_profile("go", base_dir=tmp_path, env=env) == "go"


@pytest.mark.parametrize("owner,state,accepted", [
    ("python", "stable", True), ("sidecar", "stable", False),
    ("python", "preparing", False), ("sidecar", "preparing", False),
])
def test_existing_authority_is_not_overridden_by_bootstrap_flags(tmp_path, owner, state, accepted):
    path = _owner_record(tmp_path, owner=owner, state=state)
    before = path.read_bytes()
    if accepted:
        assert validate_realtime_profile("python", base_dir=tmp_path, env={}) == "python"
    else:
        with pytest.raises(ValueError, match="handoff required"):
            validate_realtime_profile("python", base_dir=tmp_path, env={})
    assert path.read_bytes() == before


def test_custom_shadow_storage_and_pending_handoff_are_not_ignored(tmp_path):
    custom = tmp_path / "custom"
    path = _owner_record(custom, owner="sidecar")
    env = {"ADAOS_YJS_SIDECAR_SHADOW_STORAGE_DIR": str(path.parent.parent)}
    with pytest.raises(ValueError, match="handoff required"):
        validate_realtime_profile("python", base_dir=tmp_path, env=env)
    guard = tmp_path / "state/supervisor/yjs-authority-handoff.json"
    guard.parent.mkdir(parents=True)
    guard.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="pending Yjs authority handoff"):
        validate_realtime_profile("python", base_dir=tmp_path, env={})


def test_unreadable_authority_record_does_not_become_python_authority(tmp_path):
    path = _owner_record(tmp_path)
    path.write_text("not valid JSON", encoding="utf-8")
    with pytest.raises(ValueError, match="handoff required"):
        validate_realtime_profile("python", base_dir=tmp_path, env={})


def test_inaccessible_handoff_record_fails_closed(monkeypatch, tmp_path):
    from pathlib import Path
    exists = Path.exists

    def inaccessible(path):
        if path.name == "yjs-authority-handoff.json":
            raise PermissionError("fixture")
        return exists(path)

    monkeypatch.setattr(Path, "exists", inaccessible)
    with pytest.raises(ValueError, match="Cannot verify persisted Yjs authority handoff"):
        validate_realtime_profile("python", base_dir=tmp_path, env={})
