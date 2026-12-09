from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from adaos.adapters.db.sqlite_store import (
    SQLite,
    SQLiteKV,
    sqlite_connection_diagnostics_snapshot,
)
from adaos.services.registry.subnet_repo import SubnetRepo


class _FakePaths:
    def __init__(self, root: Path) -> None:
        self._root = root

    def state_dir(self) -> Path:
        return self._root


def test_reopening_current_schemas_does_not_issue_ddl(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    SQLiteKV(sql)
    SubnetRepo(sql)
    before = sqlite_connection_diagnostics_snapshot()["write_statement_total"]

    SQLiteKV(sql)
    SubnetRepo(sql)

    after = sqlite_connection_diagnostics_snapshot()["write_statement_total"]
    assert after == before


def test_node_registry_cut_and_revision_track_only_stable_descriptor_changes(
    tmp_path: Path,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    node = {
        "node_id": "member-1",
        "subnet_id": "alpha",
        "roles": ["member", "worker"],
        "hostname": "kitchen",
        "base_url": "http://member-1.local",
        "node_state": "ready",
        "last_seen": 1.0,
    }

    repo.upsert_node(node)
    initial = repo.node_registry_snapshot()
    assert initial["sequence"] == 1
    assert initial["records"] == ({
        "node_id": "member-1",
        "subnet_id": "alpha",
        "roles": ("member", "worker"),
        "hostname": "kitchen",
        "resource_revision": 1,
    },)
    first = repo.node_registry_changes(
        epoch_id=initial["epoch_id"], after_sequence=0, limit=1,
    )
    assert first["status"] == "ready"
    assert first["sequence"] == first["current_sequence"] == 1
    assert first["changes"][0]["kind"] == "upsert"
    assert first["changes"][0]["resource_revision"] == 1

    # Ordering, endpoint and liveness are observations; they do not revise the
    # stable owner descriptor or create a synthetic registry event.
    repo.upsert_node({
        **node,
        "roles": ["worker", "member"],
        "base_url": "http://member-2.local",
        "node_state": "limited",
        "last_seen": 2.0,
    })
    repo.touch_heartbeat(
        "member-1", 130.0, None, node_state="limited",
        base_url="http://member-3.local",
    )
    unchanged = repo.node_registry_snapshot()
    assert unchanged["sequence"] == 1
    assert unchanged["records"][0]["resource_revision"] == 1

    repo.upsert_node({**node, "roles": ["member", "worker", "admin"]})
    changed = repo.node_registry_snapshot()
    assert changed["sequence"] == 2
    assert changed["records"][0]["resource_revision"] == 2
    second = repo.node_registry_changes(
        epoch_id=changed["epoch_id"], after_sequence=1, limit=1,
    )
    assert second["status"] == "ready"
    assert second["changes"][0]["sequence"] == 2
    assert second["changes"][0]["resource_revision"] == 2


def test_node_registry_clear_rotates_epoch_and_old_cut_requires_resync(
    tmp_path: Path,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    repo.upsert_node({
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "kitchen", "last_seen": 1.0,
    })
    previous = repo.node_registry_snapshot()

    repo.clear_all()

    current = repo.node_registry_snapshot()
    assert current["epoch_id"] != previous["epoch_id"]
    assert current["sequence"] == 0
    assert current["records"] == ()
    result = repo.node_registry_changes(
        epoch_id=previous["epoch_id"], after_sequence=previous["sequence"], limit=10,
    )
    assert result["status"] == "resync_required"
    assert result["changes"] == ()


def test_node_registry_change_pages_advance_and_change_failure_rolls_back_owner(
    monkeypatch, tmp_path: Path,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    node = {
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "kitchen", "last_seen": 1.0,
    }
    repo.upsert_node(node)
    initial = repo.node_registry_snapshot()
    repo.upsert_node({**node, "node_id": "member-2"})
    repo.upsert_node({**node, "node_id": "member-3"})

    first = repo.node_registry_changes(
        epoch_id=initial["epoch_id"], after_sequence=1, limit=1,
    )
    assert first["status"] == "ready"
    assert first["sequence"] == 2
    assert first["has_more"] is True
    second = repo.node_registry_changes(
        epoch_id=initial["epoch_id"], after_sequence=first["sequence"], limit=1,
    )
    assert second["status"] == "ready"
    assert second["sequence"] == 3
    assert second["has_more"] is False

    def fail_append(*_args, **_kwargs):
        raise OSError("change ledger unavailable")

    monkeypatch.setattr(repo, "_append_node_registry_change", fail_append)
    with pytest.raises(OSError, match="change ledger unavailable"):
        repo.upsert_node({**node, "roles": ["member", "admin"]})
    after_failure = repo.node_registry_snapshot()
    assert after_failure["sequence"] == 3
    assert after_failure["records"][0]["roles"] == ("member",)
    assert after_failure["records"][0]["resource_revision"] == 1


def test_node_registry_process_exit_cannot_split_owner_effect_and_change(
    tmp_path: Path,
) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    repo.upsert_node({
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "kitchen", "last_seen": 1.0,
    })
    before = repo.node_registry_snapshot()
    code = """
import os, sys
from pathlib import Path
from adaos.adapters.db.sqlite_store import SQLite
from adaos.services.registry.subnet_repo import SubnetRepo
class Paths:
    def __init__(self, path): self.path = Path(path)
    def state_dir(self): return self.path
original = SubnetRepo._append_node_registry_change
def exit_after_append(con, **kwargs):
    original(con, **kwargs)
    os._exit(73)
SubnetRepo._append_node_registry_change = staticmethod(exit_after_append)
SubnetRepo(SQLite(Paths(sys.argv[1]))).upsert_node({
    "node_id": "member-1", "subnet_id": "alpha", "roles": ["member", "admin"],
    "hostname": "kitchen", "last_seen": 2.0,
})
raise AssertionError("crash point not reached")
"""
    env = dict(
        os.environ,
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(tmp_path)],
        env=env, capture_output=True, timeout=30,
    )
    assert result.returncode == 73, result.stderr.decode(errors="replace")

    after = repo.node_registry_snapshot()
    assert after["epoch_id"] == before["epoch_id"]
    assert after["sequence"] == before["sequence"] == 1
    assert after["records"][0]["roles"] == ("member",)
    assert after["records"][0]["resource_revision"] == 1
    changes = repo.node_registry_changes(
        epoch_id=before["epoch_id"], after_sequence=0, limit=10,
    )
    assert [item["sequence"] for item in changes["changes"]] == [1]


def test_process_exit_after_scoped_event_insert_rolls_back_both_ledgers(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    node = {
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "kitchen", "last_seen": 1.0,
    }
    repo.upsert_node(node)
    before = repo.node_registry_snapshot()
    scoped_before = repo.node_registry_scope_state("alpha")
    code = """
import os, sys
from pathlib import Path
from adaos.adapters.db.sqlite_store import SQLite
from adaos.services.registry.subnet_repo import SubnetRepo
class Paths:
    def __init__(self, path): self.path = Path(path)
    def state_dir(self): return self.path
original = SubnetRepo._append_node_registry_scope_change
def exit_after_append(con, **kwargs):
    original(con, **kwargs)
    os._exit(74)
SubnetRepo._append_node_registry_scope_change = staticmethod(exit_after_append)
SubnetRepo(SQLite(Paths(sys.argv[1]))).upsert_node({
    "node_id": "member-1", "subnet_id": "alpha", "roles": ["member", "admin"],
    "hostname": "kitchen", "last_seen": 2.0,
})
raise AssertionError("crash point not reached")
"""
    env = dict(
        os.environ,
        PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(tmp_path)],
        env=env, capture_output=True, timeout=30,
    )
    assert result.returncode == 74, result.stderr.decode(errors="replace")
    after = repo.node_registry_snapshot()
    scoped_after = repo.node_registry_scope_state("alpha")
    assert after["sequence"] == before["sequence"] == 1
    assert after["records"][0]["roles"] == ("member",)
    assert scoped_after == scoped_before
    changes = repo.node_registry_scoped_changes(
        "alpha", epoch_id=scoped_before["epoch_id"], after_sequence=0, limit=10,
    )
    assert changes["status"] == "ready"
    assert [(item["sequence"], item["kind"]) for item in changes["changes"]] == [(1, "upsert")]


def test_node_registry_concurrent_writes_keep_one_contiguous_sequence(
    tmp_path: Path,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda index: repo.upsert_node({
            "node_id": f"member-{index}", "subnet_id": "alpha",
            "roles": ["member"], "hostname": f"member-{index}",
            "last_seen": float(index),
        }), range(8)))

    snapshot = repo.node_registry_snapshot()
    assert snapshot["sequence"] == 8
    result = repo.node_registry_changes(
        epoch_id=snapshot["epoch_id"], after_sequence=0, limit=10,
    )
    assert result["status"] == "ready"
    assert [item["sequence"] for item in result["changes"]] == list(range(1, 9))
    assert len({item["node_id"] for item in result["changes"]}) == 8
    scoped = repo.node_registry_scope_state("alpha")
    scoped_changes = repo.node_registry_scoped_changes(
        "alpha", epoch_id=scoped["epoch_id"], after_sequence=0, limit=10,
    )
    assert scoped["sequence"] == 8 and scoped_changes["status"] == "ready"
    assert [item["sequence"] for item in scoped_changes["changes"]] == list(range(1, 9))


def test_node_registry_checkpoint_ahead_of_recovered_owner_requires_resync(
    tmp_path: Path,
) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    node = {
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "kitchen", "last_seen": 1.0,
    }
    repo.upsert_node(node)
    previous = repo.node_registry_snapshot()
    repo.upsert_node({**node, "roles": ["member", "admin"]})
    newer = repo.node_registry_snapshot()
    assert newer["sequence"] == 2

    # Model the prior reconstructible SQLite state being recovered after a
    # recent commit rollback. Consumers that had persisted cut 2 must resync.
    with sql.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "UPDATE subnet_nodes SET roles_json='[\"member\"]', resource_revision=1 WHERE node_id=?",
            ("member-1",),
        )
        con.execute("DELETE FROM subnet_node_registry_changes WHERE sequence=2")
        con.execute(
            "UPDATE subnet_node_registry_state SET sequence=1 WHERE singleton=1"
        )
        con.commit()

    changes = repo.node_registry_changes(
        epoch_id=newer["epoch_id"], after_sequence=newer["sequence"], limit=10,
    )
    page = repo.node_registry_page(
        epoch_id=newer["epoch_id"], sequence=newer["sequence"],
    )
    found = repo.node_registry_get(
        "member-1", epoch_id=newer["epoch_id"], sequence=newer["sequence"],
    )
    assert changes["status"] == "resync_required"
    assert page["status"] == "resync_required" and not page["records"]
    assert found["status"] == "resync_required" and found["record"] is None
    recovered = repo.node_registry_snapshot()
    assert recovered["epoch_id"] == previous["epoch_id"]
    assert recovered["sequence"] == 1


def test_node_registry_keyset_pages_use_one_exact_owner_cut(tmp_path: Path) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    for index in range(3):
        repo.upsert_node({
            "node_id": f"member-{index}", "subnet_id": "alpha",
            "roles": ["member"], "hostname": f"member-{index}",
            "last_seen": float(index),
        })

    first = repo.node_registry_page(limit=2)
    assert first["status"] == "ready"
    assert [item["node_id"] for item in first["records"]] == ["member-0", "member-1"]
    assert first["has_more"] is True
    second = repo.node_registry_page(
        epoch_id=first["epoch_id"], sequence=first["sequence"],
        after_node_id=first["next_anchor"], limit=2,
    )
    assert second["status"] == "ready"
    assert [item["node_id"] for item in second["records"]] == ["member-2"]
    assert second["has_more"] is False

    repo.upsert_node({
        "node_id": "member-0", "subnet_id": "alpha",
        "roles": ["member", "admin"], "hostname": "member-0",
        "last_seen": 0.0,
    })
    stale = repo.node_registry_page(
        epoch_id=first["epoch_id"], sequence=first["sequence"],
        after_node_id=first["next_anchor"], limit=2,
    )
    assert stale["status"] == "resync_required"
    assert stale["records"] == ()


def test_node_registry_get_is_addressed_and_rejects_a_stale_exact_cut(
    tmp_path: Path,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    repo.upsert_node({
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "kitchen", "last_seen": 1.0,
    })
    cut = repo.node_registry_snapshot()

    found = repo.node_registry_get("member-1")
    exact = repo.node_registry_get(
        "member-1", epoch_id=cut["epoch_id"], sequence=cut["sequence"],
    )
    missing = repo.node_registry_get("missing")
    assert found["status"] == "ready"
    assert exact == found
    assert missing["status"] == "not_found" and missing["record"] is None

    repo.upsert_node({
        "node_id": "member-1", "subnet_id": "alpha",
        "roles": ["member", "admin"], "hostname": "kitchen",
        "last_seen": 2.0,
    })
    stale = repo.node_registry_get(
        "member-1", epoch_id=cut["epoch_id"], sequence=cut["sequence"],
    )
    assert stale["status"] == "resync_required"
    assert stale["record"] is None


def test_node_registry_keyset_page_requires_complete_and_bounded_cut(
    tmp_path: Path,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    with pytest.raises(ValueError, match="incomplete"):
        repo.node_registry_page(epoch_id="owner")
    with pytest.raises(ValueError, match="page anchor"):
        repo.node_registry_page(after_node_id="member-1")
    with pytest.raises(ValueError, match="page sequence"):
        repo.node_registry_page(epoch_id="owner", sequence=True)
    with pytest.raises(ValueError, match="page limit"):
        repo.node_registry_page(limit=101)


def test_node_registry_rejects_blank_stable_identity(tmp_path: Path) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    with pytest.raises(ValueError, match="node_id is required"):
        repo.upsert_node({"node_id": " ", "subnet_id": "alpha"})
    snapshot = repo.node_registry_snapshot()
    assert snapshot["sequence"] == 0
    assert snapshot["records"] == ()


def test_node_registry_retention_requires_resync_for_expired_cut(
    monkeypatch, tmp_path: Path,
) -> None:
    from adaos.services.registry import subnet_repo as subnet_repo_module

    monkeypatch.setattr(subnet_repo_module, "_NODE_CHANGE_RETENTION", 2)
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    for index in range(3):
        repo.upsert_node({
            "node_id": f"member-{index}", "subnet_id": "alpha",
            "roles": ["member"], "hostname": f"member-{index}",
            "last_seen": float(index),
        })

    snapshot = repo.node_registry_snapshot()
    expired = repo.node_registry_changes(
        epoch_id=snapshot["epoch_id"], after_sequence=0, limit=10,
    )
    assert expired["status"] == "resync_required"
    retained = repo.node_registry_changes(
        epoch_id=snapshot["epoch_id"], after_sequence=1, limit=10,
    )
    assert retained["status"] == "ready"
    assert [item["sequence"] for item in retained["changes"]] == [2, 3]


def test_node_registry_change_gap_requires_resync(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    for index in range(3):
        repo.upsert_node({
            "node_id": f"member-{index}", "subnet_id": "alpha",
            "roles": ["member"], "hostname": f"member-{index}",
            "last_seen": float(index),
        })
    snapshot = repo.node_registry_snapshot()
    with sql.connect() as con:
        con.execute("DELETE FROM subnet_node_registry_changes WHERE sequence=2")
        con.commit()

    result = repo.node_registry_changes(
        epoch_id=snapshot["epoch_id"], after_sequence=0, limit=10,
    )
    assert result["status"] == "resync_required"
    assert result["changes"] == ()


def test_legacy_node_rows_migrate_without_fabricating_historical_changes(
    tmp_path: Path,
) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    node = {
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "kitchen", "last_seen": 1.0,
    }
    repo.upsert_node(node)
    with sql.connect() as con:
        con.execute("DROP TABLE subnet_node_registry_changes")
        con.execute("DROP TABLE subnet_node_registry_state")
        con.execute("ALTER TABLE subnet_nodes DROP COLUMN resource_revision")
        con.commit()

    migrated = SubnetRepo(sql)
    snapshot = migrated.node_registry_snapshot()
    assert snapshot["sequence"] == 0
    assert snapshot["records"][0]["resource_revision"] == 1
    assert migrated.node_registry_changes(
        epoch_id=snapshot["epoch_id"], after_sequence=0, limit=10,
    )["changes"] == ()

    migrated.upsert_node({**node, "roles": ["member", "admin"]})
    after_update = migrated.node_registry_snapshot()
    assert after_update["sequence"] == 1
    assert after_update["records"][0]["resource_revision"] == 2


@pytest.mark.parametrize(
    ("epoch_id", "after_sequence", "limit"),
    [("", 0, 1), ("epoch", True, 1), ("epoch", -1, 1), ("epoch", 0, 0), ("epoch", 0, 1001)],
)
def test_node_registry_change_request_is_bounded(
    tmp_path: Path, epoch_id: str, after_sequence: int, limit: int,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    with pytest.raises(ValueError):
        repo.node_registry_changes(
            epoch_id=epoch_id, after_sequence=after_sequence, limit=limit,
        )


def test_touch_heartbeat_does_not_rewrite_unchanged_capacity(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    repo.upsert_node(
        {
            "node_id": "member-1",
            "subnet_id": "alpha",
            "roles": ["member"],
            "hostname": "member-1",
            "base_url": "http://member-1.local",
            "node_state": "ready",
            "last_seen": 1.0,
        }
    )
    capacity = {
        "io": [{"io_type": "webrtc_media", "capabilities": ["webrtc:av"], "priority": 60}],
        "skills": [{"name": "voice_chat_skill", "version": "1.0.0", "active": True}],
        "scenarios": [{"name": "web_desktop", "version": "1.0.0", "active": True}],
    }
    repo.replace_io_capacity("member-1", capacity["io"])
    repo.replace_skill_capacity("member-1", capacity["skills"])
    repo.replace_scenario_capacity("member-1", capacity["scenarios"])

    before = {
        "io": repo.io_for_node("member-1"),
        "skills": repo.skills_for_node("member-1"),
        "scenarios": repo.scenarios_for_node("member-1"),
    }

    repo.touch_heartbeat("member-1", 2.0, capacity, node_state="ready")

    after = {
        "io": repo.io_for_node("member-1"),
        "skills": repo.skills_for_node("member-1"),
        "scenarios": repo.scenarios_for_node("member-1"),
    }
    assert after == before


def test_touch_heartbeat_rewrites_capacity_when_materially_changed(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    repo.upsert_node(
        {
            "node_id": "member-1",
            "subnet_id": "alpha",
            "roles": ["member"],
            "hostname": "member-1",
            "base_url": "http://member-1.local",
            "node_state": "ready",
            "last_seen": 1.0,
        }
    )
    repo.replace_skill_capacity("member-1", [{"name": "voice_chat_skill", "version": "1.0.0", "active": True}])
    before = repo.skills_for_node("member-1")

    repo.touch_heartbeat(
        "member-1",
        2.0,
        {"skills": [{"name": "voice_chat_skill", "version": "1.1.0", "active": True}]},
        node_state="ready",
    )

    after = repo.skills_for_node("member-1")
    assert after != before
    assert after[0]["version"] == "1.1.0"


def test_replace_capacity_snapshot_is_atomic_and_skips_identical_projection(
    tmp_path: Path,
) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    capacity = {
        "io": [{"io_type": "stdout", "capabilities": ["text"]}],
        "skills": [{"name": "weather", "version": "1.0.0", "active": True}],
        "scenarios": [{"name": "desktop", "version": "1.0.0", "active": True}],
    }

    assert repo.replace_capacity_snapshot("member-1", capacity) is True
    assert repo.replace_capacity_snapshot("member-1", capacity) is False
    assert repo.io_for_node("member-1")[0]["io_type"] == "stdout"
    assert repo.skills_for_node("member-1")[0]["name"] == "weather"
    assert repo.scenarios_for_node("member-1")[0]["name"] == "desktop"


def test_capacity_cache_can_be_invalidated_after_external_write(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    api_repo = SubnetRepo(sql)
    cli_repo = SubnetRepo(sql)
    api_repo.upsert_node(
        {
            "node_id": "member-1",
            "subnet_id": "alpha",
            "roles": ["hub"],
            "hostname": "member-1",
            "base_url": "http://member-1.local",
            "node_state": "ready",
            "last_seen": 1.0,
        }
    )
    api_repo.replace_skill_capacity(
        "member-1",
        [{"name": "voice_chat_skill", "version": "1.0.0", "active": True}],
    )
    assert [item["name"] for item in api_repo.skills_for_node("member-1")] == ["voice_chat_skill"]

    cli_repo.replace_skill_capacity(
        "member-1",
        [
            {"name": "voice_chat_skill", "version": "1.0.0", "active": True},
            {"name": "cv_descriptor", "version": "0.1.1", "active": True},
        ],
    )
    assert [item["name"] for item in api_repo.skills_for_node("member-1")] == ["voice_chat_skill"]

    api_repo.invalidate_capacity_cache("member-1")

    assert {item["name"] for item in api_repo.skills_for_node("member-1")} == {
        "voice_chat_skill",
        "cv_descriptor",
    }


def test_touch_heartbeat_updates_base_url_when_runtime_port_changes(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    repo.upsert_node(
        {
            "node_id": "member-1",
            "subnet_id": "alpha",
            "roles": ["member"],
            "hostname": "member-1",
            "base_url": "http://127.0.0.1:8779",
            "node_state": "ready",
            "last_seen": 1.0,
        }
    )

    repo.touch_heartbeat("member-1", 2.0, None, node_state="ready", base_url="http://127.0.0.1:8778")

    node = repo.get_node("member-1")
    assert node is not None
    assert node["base_url"] == "http://127.0.0.1:8778"


def test_touch_heartbeat_skips_recent_unchanged_durable_projection(
    tmp_path: Path,
) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    observed_at = time.time()
    repo.upsert_node(
        {
            "node_id": "member-1",
            "subnet_id": "alpha",
            "roles": ["member"],
            "hostname": "member-1",
            "base_url": "http://member-1.local",
            "node_state": "ready",
            "last_seen": observed_at,
        }
    )

    repo.touch_heartbeat(
        "member-1",
        observed_at + 1.0,
        None,
        node_state="ready",
        base_url="http://member-1.local",
    )
    unchanged = repo.get_node("member-1")
    assert unchanged is not None
    assert unchanged["last_seen"] == observed_at

    repo.touch_heartbeat(
        "member-1",
        observed_at + 2.0,
        None,
        node_state="limited",
        base_url="http://member-1.local",
    )
    changed = repo.get_node("member-1")
    assert changed is not None
    assert changed["last_seen"] == observed_at + 2.0
    assert changed["node_state"] == "limited"


def test_runtime_projection_accepts_connected_to_subnet_alias_and_returns_legacy_field(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)

    repo.upsert_runtime_projection(
        "member-1",
        {
            "captured_at": 2.0,
            "node_names": ["Kitchen member"],
            "primary_node_name": "Kitchen member",
            "ready": True,
            "node_state": "ready",
            "route_mode": "p2p",
            "connected_to_subnet": False,
            "snapshot": {
                "captured_at": 2.0,
                "connected_to_subnet": False,
            },
        },
    )

    projection = repo.runtime_projection_for_node("member-1")

    assert projection["connected_to_subnet"] is False
    assert projection["connected_to_hub"] is False


def test_scoped_node_sequences_do_not_invalidate_other_subnet_and_report_scope_moves(
    tmp_path: Path,
) -> None:
    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    repo.upsert_node({
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "alpha-member", "last_seen": 1.0,
    })
    repo.upsert_node({
        "node_id": "member-2", "subnet_id": "beta", "roles": ["member"],
        "hostname": "beta-member", "last_seen": 1.0,
    })
    alpha = repo.node_registry_scope_state("alpha")
    beta = repo.node_registry_scope_state("beta")
    assert alpha["sequence"] == beta["sequence"] == 1

    alpha_page = repo.node_registry_scoped_page(
        "alpha", epoch_id=alpha["epoch_id"], sequence=alpha["sequence"], limit=10,
    )
    assert [item["node_id"] for item in alpha_page["records"]] == ["member-1"]

    # A Beta descriptor write advances Beta's cut without invalidating Alpha.
    repo.upsert_node({
        "node_id": "member-2", "subnet_id": "beta", "roles": ["member", "worker"],
        "hostname": "beta-member", "last_seen": 2.0,
    })
    assert repo.node_registry_scoped_page(
        "alpha", epoch_id=alpha["epoch_id"], sequence=alpha["sequence"], limit=10,
    )["status"] == "ready"
    empty_alpha = repo.node_registry_scoped_changes(
        "alpha", epoch_id=alpha["epoch_id"], after_sequence=alpha["sequence"], limit=10,
    )
    assert empty_alpha["status"] == "ready" and empty_alpha["changes"] == ()
    beta_changes = repo.node_registry_scoped_changes(
        "beta", epoch_id=beta["epoch_id"], after_sequence=beta["sequence"], limit=10,
    )
    assert [(item["node_id"], item["kind"], item["resource_revision"]) for item in beta_changes["changes"]] == [
        ("member-2", "upsert", 2),
    ]

    # Moving a node out of Alpha is an Alpha tombstone plus a Beta upsert.
    repo.upsert_node({
        "node_id": "member-1", "subnet_id": "beta", "roles": ["member"],
        "hostname": "alpha-member", "last_seen": 3.0,
    })
    alpha_changes = repo.node_registry_scoped_changes(
        "alpha", epoch_id=alpha["epoch_id"], after_sequence=alpha["sequence"], limit=10,
    )
    beta_after_move = repo.node_registry_scoped_changes(
        "beta", epoch_id=beta["epoch_id"], after_sequence=beta_changes["sequence"], limit=10,
    )
    assert [(item["node_id"], item["kind"], item["resource_revision"]) for item in alpha_changes["changes"]] == [
        ("member-1", "remove", 1),
    ]
    assert [(item["node_id"], item["kind"], item["resource_revision"]) for item in beta_after_move["changes"]] == [
        ("member-1", "upsert", 2),
    ]
    assert repo.node_registry_scoped_page(
        "alpha", epoch_id=alpha["epoch_id"], sequence=alpha["sequence"], limit=10,
    )["status"] == "resync_required"
    repo.clear_all()
    rotated = repo.node_registry_scope_state("alpha")
    assert rotated["epoch_id"] != alpha["epoch_id"] and rotated["sequence"] == 0
    assert repo.node_registry_scoped_changes(
        "alpha", epoch_id=alpha["epoch_id"], after_sequence=alpha["sequence"], limit=10,
    )["status"] == "resync_required"


def test_scope_ledger_migration_starts_without_fabricated_change_history(tmp_path: Path) -> None:
    sql = SQLite(_FakePaths(tmp_path))
    repo = SubnetRepo(sql)
    repo.upsert_node({
        "node_id": "member-1", "subnet_id": "alpha", "roles": ["member"],
        "hostname": "alpha-member", "last_seen": 1.0,
    })
    with sql.connect() as con:
        con.execute("DROP TABLE subnet_node_registry_scope_changes")
        con.execute("DROP TABLE subnet_node_registry_scope_state")
        con.commit()

    migrated = SubnetRepo(sql)
    scope = migrated.node_registry_scope_state("alpha")
    assert scope["sequence"] == 0
    current = migrated.node_registry_scoped_page("alpha", limit=10)
    assert current["records"][0]["resource_revision"] == 1
    empty = migrated.node_registry_scoped_changes(
        "alpha", epoch_id=scope["epoch_id"], after_sequence=0, limit=10,
    )
    assert empty["status"] == "ready" and empty["changes"] == ()
