from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading

import pytest

from adaos.adapters.db import sqlite as sqlite_db
from adaos.adapters.db.access_link_store import (
    ACCESS_LINK_FORMAT_ENV,
    ACCESS_LINK_FORMAT_MARKER,
    access_link_transaction,
    export_legacy_registry_for_offline_rollback,
    indexed_access_link_store_active,
    initialize_access_link_store,
)
from adaos.adapters.db.access_link_store_legacy_bridge import (
    AccessLinkTransaction as LegacyTransaction,
    access_link_transaction as legacy_transaction,
    verify_legacy_access_link_storage,
)
from adaos.services import access_links
from adaos.services.agent_context import get_ctx


def _legacy():
    return {
        "browsers": {
            "retired": {"id": "retired", "revoked": True, "admission_policy": "deny",
                        "display_name": "retired browser", "last_seen_at": 100.0},
            "active": {"id": "active", "admission_policy": "allow",
                       "labels": [{"text": "desk", "locale": "und", "role": "alias"}],
                       "browser_family": "Chrome", "last_seen_at": 125.0, "online": True},
        },
        "members": {"member": {"id": "member", "hostname": "fixture-host"}},
        "redevices": {"endpoint": {"id": "endpoint", "endpoint_policy": {"endpoint_id": "endpoint"}}},
    }


def test_migration_is_atomic_indexed_and_preserves_facts_and_presence():
    payload = _legacy()
    sqlite_db.durable_state_put("access_links", "registry", payload)
    initialize_access_link_store()
    assert sqlite_db.durable_state_get("access_links", "registry") is None
    archive = sqlite_db.durable_state_get("access_links_migration", "registry_v0_archive")
    assert {k: archive[k] for k in payload} == payload
    with access_link_transaction() as tx:
        assert "last_seen_at" not in tx.facts("browser", "active")
        assert tx.get("browser", "active") == payload["browsers"]["active"]
        assert tx.get("member", "member") == payload["members"]["member"]
        assert tx.get("redevice", "endpoint") == payload["redevices"]["endpoint"]
        assert tx.facts("browser", "retired")["admission_policy"] == "deny"
        assert tx.facts("browser", "active")["admission_policy"] == "allow"
    # A bridge must not become an alternate live writer against indexed data.
    with pytest.raises(RuntimeError, match="legacy_bridge_requires_export"):
        access_links.authorize_link("browser", "active")
    with pytest.raises(RuntimeError, match="legacy_bridge_requires_export"):
        verify_legacy_access_link_storage()
    with get_ctx().sql.connect(read_only=True) as con:
        plan = con.execute(
            "EXPLAIN QUERY PLAN SELECT facts_json FROM access_link_facts WHERE kind=? AND entry_id=?",
            ("browser", "active"),
        ).fetchall()
    assert any("SEARCH" in row[-1] and "INDEX" in row[-1] for row in plan)


def test_failed_migration_does_not_replace_existing_facts():
    payload = _legacy()
    payload["browsers"]["invalid"] = "not a record"
    sqlite_db.durable_state_put("access_links", "registry", payload)
    with pytest.raises(ValueError, match="invalid_legacy_entry"):
        initialize_access_link_store()
    assert not indexed_access_link_store_active(get_ctx().sql)
    assert sqlite_db.durable_state_get("access_links", "registry")["browsers"] == payload["browsers"]


def test_passive_and_unqualified_supervisor_cannot_migrate_policy(monkeypatch):
    sqlite_db.durable_state_put("access_links", "registry", _legacy())
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    with pytest.raises(RuntimeError, match="not_initialized"):
        initialize_access_link_store()
    with pytest.raises(RuntimeError, match="write_not_authorized"):
        with access_link_transaction(write=True):
            pass
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "active")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.delenv(ACCESS_LINK_FORMAT_ENV, raising=False)
    verify_legacy_access_link_storage()
    with pytest.raises(RuntimeError, match="requires_qualified_supervisor"):
        initialize_access_link_store()
    assert sqlite_db.durable_state_get("access_links", "registry") is not None
    monkeypatch.setenv(ACCESS_LINK_FORMAT_ENV, "indexed-v1")
    initialize_access_link_store()
    assert indexed_access_link_store_active(get_ctx().sql)


def test_bridge_candidate_can_observe_legacy_under_old_controller_without_migration(monkeypatch):
    assert not (Path(__file__).resolve().parents[1] / ACCESS_LINK_FORMAT_MARKER).exists()
    sqlite_db.durable_state_put("access_links", "registry", _legacy())
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_RUNTIME_TRANSITION_ROLE", "candidate")
    monkeypatch.setenv("ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED", "0")
    monkeypatch.delenv(ACCESS_LINK_FORMAT_ENV, raising=False)
    verify_legacy_access_link_storage()
    assert access_links.authorize_link("browser", "retired") == (False, "denied")
    assert access_links.authorize_link("browser", "active") == (True, None)
    with pytest.raises(RuntimeError, match="write_not_authorized"):
        access_links.touch_browser_session("active", online=False)
    assert not indexed_access_link_store_active(get_ctx().sql)
    assert sqlite_db.durable_state_get("access_links", "registry")["browsers"] == _legacy()["browsers"]


def test_bridge_admission_normalizes_only_requested_policy_record(monkeypatch):
    with legacy_transaction(write=True) as tx:
        for index in range(3000):
            tx.put("browser", f"historical-{index}", {"id": f"historical-{index}"})
        tx.put("browser", "current", {"id": "current", "admission_policy": "allow"})
    monkeypatch.setattr(LegacyTransaction, "entries", lambda *args: pytest.fail("inventory traversal"))
    monkeypatch.setattr(LegacyTransaction, "get", lambda *args: pytest.fail("presence read"))
    original = access_links._normalize_entry
    observed = []
    def normalized(kind, entry_id, raw):
        observed.append(entry_id)
        return original(kind, entry_id, raw)
    monkeypatch.setattr(access_links, "_normalize_entry", normalized)
    assert access_links.authorize_link("browser", "current") == (True, None)
    assert observed == ["current"]


def test_presence_touches_preserve_unchanged_policy_facts_in_legacy_record(monkeypatch):
    monkeypatch.setattr(access_links, "_emit_entity_registry_changed_if_needed", lambda *args, **kwargs: None)
    access_links.touch_browser_session("browser", online=True, browser_family="Chrome")
    with legacy_transaction() as tx:
        before = tx.facts("browser", "browser"), tx.get("browser", "browser")
    access_links.touch_browser_session("browser", online=False, browser_family="Chrome")
    with legacy_transaction() as tx:
        after = tx.facts("browser", "browser"), tx.get("browser", "browser")
    assert before[0] == after[0]
    assert before[1] != after[1]
    assert after[1]["online"] is False
    assert not indexed_access_link_store_active(get_ctx().sql)


def test_concurrent_presence_and_policy_commit_keep_latest_denial(monkeypatch):
    monkeypatch.setattr(access_links, "_emit_entity_registry_changed_if_needed", lambda *args, **kwargs: None)
    monkeypatch.setattr(access_links, "_request_browser_runtime_disconnect", lambda *args: None)
    access_links.touch_browser_session("browser", online=True)
    ready = threading.Barrier(2)

    def presence():
        ready.wait(timeout=5)
        for _ in range(5):
            access_links.touch_browser_session("browser", online=True, connection_state="connected")

    def revoke():
        ready.wait(timeout=5)
        access_links.deny_link("browser", "browser")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(presence), executor.submit(revoke)]
        for future in futures:
            future.result(timeout=15)
    assert access_links.authorize_link("browser", "browser") == (False, "denied")
    assert access_links.get_link("browser", "browser")["revoked"] is True


def test_expiry_is_retained_as_a_policy_fact_not_purged_by_presence(monkeypatch):
    monkeypatch.setattr(access_links, "_emit_entity_registry_changed_if_needed", lambda *args, **kwargs: None)
    monkeypatch.setattr(access_links, "_now_ts", lambda: 1000.0)
    access_links.set_link_lifetime("browser", "session", "1h")
    monkeypatch.setattr(access_links, "_now_ts", lambda: 5000.0)
    assert access_links.get_link("browser", "session") is None
    assert access_links.authorize_link("browser", "session") == (False, "expired")
    access_links.touch_browser_session("session", online=True)
    assert access_links.authorize_link("browser", "session") == (False, "expired")


def test_offline_rollback_exports_current_facts_not_original_snapshot(monkeypatch):
    monkeypatch.setattr(access_links, "_emit_entity_registry_changed_if_needed", lambda *args, **kwargs: None)
    monkeypatch.setattr(access_links, "_request_browser_runtime_disconnect", lambda *args: None)
    sql = get_ctx().sql
    sqlite_db.durable_state_put("access_links", "registry", _legacy())
    initialize_access_link_store(sql)
    with access_link_transaction(write=True, sql=sql) as tx:
        active = tx.get("browser", "active")
        active["admission_policy"] = "deny"
        tx.put("browser", "active", active)
        tx.put("browser", "new-browser", {"id": "new-browser", "browser_family": "Chrome", "online": True})
    assert export_legacy_registry_for_offline_rollback(sql)
    assert not indexed_access_link_store_active(sql)
    legacy = sqlite_db.durable_state_get("access_links", "registry")
    assert legacy["browsers"]["active"]["admission_policy"] == "deny"
    assert legacy["browsers"]["new-browser"]["online"] is True
    assert not export_legacy_registry_for_offline_rollback(sql)
    assert access_links.authorize_link("browser", "active") == (False, "denied")
    assert access_links.get_link("browser", "new-browser")["online"] is True
    access_links.touch_browser_session("new-browser", online=False)
    initialize_access_link_store(sql)
    with access_link_transaction(sql=sql) as tx:
        assert tx.facts("browser", "active")["admission_policy"] == "deny"
        assert tx.get("browser", "new-browser")["online"] is False


def test_bridge_invalid_legacy_facts_fail_closed_and_failed_write_is_atomic():
    payload = _legacy()
    payload["browsers"]["broken"] = "not a record"
    sqlite_db.durable_state_put("access_links", "registry", payload)
    with pytest.raises(ValueError, match="invalid_legacy_entry"):
        access_links.authorize_link("browser", "broken")
    with pytest.raises(RuntimeError, match="fixture abort"):
        with legacy_transaction(write=True) as tx:
            tx.delete("browser", "retired")
            raise RuntimeError("fixture abort")
    assert sqlite_db.durable_state_get("access_links", "registry")["browsers"] == payload["browsers"]
    with legacy_transaction() as tx:
        with pytest.raises(RuntimeError, match="write_not_authorized"):
            tx.delete("browser", "retired")
