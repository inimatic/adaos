"""Controller-first format admission and lossless offline rollback."""
import json
from types import SimpleNamespace

import pytest

from adaos.adapters.db import sqlite as sqlite_db
from adaos.adapters.db.access_link_store import (
    ACCESS_LINK_FORMAT_ENV,
    ACCESS_LINK_FORMAT_INDEXED,
    ACCESS_LINK_FORMAT_MARKER,
    access_link_transaction,
    indexed_access_link_store_active,
    initialize_access_link_store,
)
from adaos.apps import supervisor
from adaos.apps.supervisor import SupervisorManager
from adaos.services.agent_context import get_ctx


def test_controller_release_precedes_indexed_runtime_transition(monkeypatch, tmp_path):
    root = tmp_path / "verified-source"
    marker = root / ACCESS_LINK_FORMAT_MARKER
    marker.parent.mkdir(parents=True)
    sql = get_ctx().sql
    sqlite_db.durable_state_put("access_links", "registry", {
        "browsers": {"browser": {"id": "browser", "admission_policy": "allow"}},
        "members": {}, "redevices": {},
    })
    manager = SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877, token="test")
    env = {ACCESS_LINK_FORMAT_ENV: "stale"}
    # The controller-only release contains the adapter, but deliberately
    # keeps the old runtime's format. No migration occurs on its launch.
    manager._prepare_access_link_runtime_format(env, str(root), passive=False)
    assert ACCESS_LINK_FORMAT_ENV not in env
    assert not indexed_access_link_store_active(sql)

    marker.write_text(json.dumps({"format": ACCESS_LINK_FORMAT_INDEXED}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="requires_cold_transition"):
        manager._prepare_access_link_runtime_format(env, str(root), passive=True)
    manager._prepare_access_link_runtime_format(env, str(root), passive=False)
    assert env[ACCESS_LINK_FORMAT_ENV] == ACCESS_LINK_FORMAT_INDEXED
    assert not indexed_access_link_store_active(sql)
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    monkeypatch.setenv(ACCESS_LINK_FORMAT_ENV, env[ACCESS_LINK_FORMAT_ENV])
    initialize_access_link_store(sql)
    manager._prepare_access_link_runtime_format(env, str(root), passive=True)
    with access_link_transaction(write=True, sql=sql) as tx:
        item = tx.get("browser", "browser")
        item["admission_policy"] = "deny"
        tx.put("browser", "browser", item)

    # A stale controller is not authorized merely because a previous
    # indexed runtime initialized the database.
    monkeypatch.delenv(ACCESS_LINK_FORMAT_ENV)
    with pytest.raises(RuntimeError, match="requires_qualified_supervisor"):
        initialize_access_link_store(sql)

    marker.unlink()
    with pytest.raises(RuntimeError, match="requires_cold_rollback"):
        manager._prepare_access_link_runtime_format(env, str(root), passive=True)
    manager._proc = SimpleNamespace(poll=lambda: None)
    with pytest.raises(RuntimeError, match="current_writer_still_running"):
        manager._prepare_access_link_runtime_format(env, str(root), passive=False)
    manager._proc = None
    assert indexed_access_link_store_active(sql)
    manager._prepare_access_link_runtime_format(env, str(root), passive=False)
    assert not indexed_access_link_store_active(sql)
    assert ACCESS_LINK_FORMAT_ENV not in env
    assert sqlite_db.durable_state_get("access_links", "registry")[
        "browsers"]["browser"]["admission_policy"] == "deny"


def test_controller_rejects_unknown_target_format(tmp_path):
    marker = tmp_path / ACCESS_LINK_FORMAT_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text('{"format":"future"}', encoding="utf-8")
    manager = SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877, token="test")
    with pytest.raises(RuntimeError, match="target_format_unsupported"):
        manager._prepare_access_link_runtime_format({}, str(tmp_path), passive=False)


@pytest.mark.asyncio
async def test_prepared_format_change_is_planned_cold_not_failed_prewarm(monkeypatch, tmp_path):
    marker = tmp_path / ACCESS_LINK_FORMAT_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"format": ACCESS_LINK_FORMAT_INDEXED}), encoding="utf-8")
    monkeypatch.setattr(supervisor, "read_slot_manifest", lambda slot: {"repo_dir": str(tmp_path)})
    manager = SupervisorManager(runtime_host="127.0.0.1", runtime_port=8877, token="test")
    receipt = await manager._candidate_prewarm(target_slot="B")
    assert receipt["state"] == "format_transition_cold"
    assert receipt["attempted"] is False
    assert not indexed_access_link_store_active(get_ctx().sql)
