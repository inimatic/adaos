"""Core supplies grants. A denied tool must not reach the owner database."""
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest
import yaml

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL))
from handlers import main, event_tools


@pytest.mark.parametrize("module,name,args,permission", [
    (main, "enqueue", ("a"*64,), "workspace.write"),
    (main, "resume", ("b"*32, 1), "workspace.write"),
    (main, "cancel", ("b"*32, 1), "workspace.write"),
    (event_tools, "process_event", ("b"*32,), "workspace.write"),
    (main, "processing_options", (), "workspace.read"),
    (main, "drain", (), "workspace.write"),
    (main, "rehydrate", (), "workspace.write"),
])
def test_core_grant_required_before_owner_access(module, name, args, permission, monkeypatch):
    manifest = yaml.safe_load((SKILL / "skill.yaml").read_text(encoding="utf8"))
    assert "execution.jobs" in manifest["capabilities"]
    declaration = next(t for t in manifest["tools"] if t["name"] == name)
    assert permission in declaration["permissions"]
    if name in {"enqueue", "resume", "process_event", "rehydrate"}:
        assert declaration.get("durable_replay", False) is (name != "rehydrate")
        assert declaration["application_access"] == {"permission": permission}
        assert declaration["side_effects"] == "local_write"
    require = Mock(side_effect=PermissionError)
    monkeypatch.setattr(module.access, "require", require)
    monkeypatch.setattr(module, "_store", lambda: pytest.fail("unverified owner access"))
    with pytest.raises(PermissionError):
        getattr(module, name)(*args)
    require.assert_called_once_with(permission)
