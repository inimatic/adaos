from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api import application_access as application_access_api
from adaos.apps.api.auth import require_token
from adaos.domain.application_access import ApplicationAccessGrant
from adaos.services.applications import access


_CACHE_STAT_KEYS = (
    "hit_total",
    "miss_total",
    "signature_invalidation_total",
    "release_invalidation_total",
    "grant_collection_invalidation_total",
    "grant_content_invalidation_total",
    "role_invalidation_total",
    "deny_invalidation_total",
    "source_retry_total",
    "source_unstable_total",
    "eviction_total",
    "prepared_owner_bypass_total",
    "uncacheable_store_bypass_total",
)


class _CompatibilityStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.release_reads = 0
        self.grant_reads = 0
        self.mutate_marker_on_grant_read = False
        self._did_mutate_marker = False
        self.release_path = self._release_path("demo", "release-v1")
        self.release_path.parent.mkdir(parents=True, exist_ok=True)
        self.release_path.write_text("release", encoding="utf-8")
        self.marker_path = root / "application_access_grants" / ".collection-revision.json"
        self.marker_path.parent.mkdir(parents=True, exist_ok=True)
        self.marker_path.write_text("0", encoding="utf-8")

    def _release_path(self, application_id: str, release_digest: str) -> Path:
        return self.root / "releases" / application_id / f"{release_digest}.json"

    def get_release(self, application_id: str, release_digest: str):
        self.release_reads += 1
        return SimpleNamespace(permission_profile=None)

    def list_application_access_grants(self, application_id: str, *, subject_ref: str):
        self.grant_reads += 1
        if self.mutate_marker_on_grant_read and not self._did_mutate_marker:
            self.marker_path.write_text("changed-during-read", encoding="utf-8")
            self._did_mutate_marker = True
        return (f"grant:{application_id}:{subject_ref}",)


def _reset_cache(monkeypatch, *, capacity: int = 256) -> None:
    monkeypatch.setattr(access, "_DECISION_INPUT_CACHE_LOCK", Lock())
    monkeypatch.setattr(access, "_DECISION_INPUT_CACHE", {})
    monkeypatch.setattr(access, "_DECISION_INPUT_CACHE_MAX", capacity)
    monkeypatch.setattr(
        access,
        "_DECISION_INPUT_CACHE_STATS",
        {key: 0 for key in _CACHE_STAT_KEYS},
    )


def test_decision_input_cache_reports_hit_and_grant_signature_invalidation(
    tmp_path: Path, monkeypatch
) -> None:
    from adaos.services.policy.live_input_diagnostics import live_policy_input_commit_counts

    _reset_cache(monkeypatch)
    live_commits = live_policy_input_commit_counts()
    store = _CompatibilityStore(tmp_path)
    request = (store, "demo", "release-v1", "user:1")

    access._decision_inputs(*request)
    access._decision_inputs(*request)
    store.marker_path.write_text("revision-2", encoding="utf-8")
    access._decision_inputs(*request)

    snapshot = access.decision_input_cache_diagnostics_snapshot()
    assert snapshot == {
        "schema": "adaos.application_access_input_cache_diagnostics.v1",
        "scope": "process",
        "capacity": 256,
        "size": 1,
        "live_policy_inputs": ["membership", "session", "approval"],
        "hit_total": 1,
        "miss_total": 2,
        "signature_invalidation_total": 1,
        "release_invalidation_total": 0,
        "grant_collection_invalidation_total": 1,
        "grant_content_invalidation_total": 0,
        "role_invalidation_total": 0,
        "deny_invalidation_total": 0,
        "source_retry_total": 0,
        "source_unstable_total": 0,
        "eviction_total": 0,
        "prepared_owner_bypass_total": 0,
        "uncacheable_store_bypass_total": 0,
        **live_commits,
    }
    assert store.release_reads == 2
    assert store.grant_reads == 2


def test_decision_input_cache_distinguishes_changed_grants_roles_and_denies(tmp_path: Path, monkeypatch) -> None:
    _reset_cache(monkeypatch)
    store = _CompatibilityStore(tmp_path)
    observed = ApplicationAccessGrant(
        grant_id="grant:current", subject_ref="user:1", application_id="demo",
        application_roles=("viewer",), permission_ceiling=("workspace.read",), explicit_denies=(),
        constraints={}, issuer_ref="user:owner", reviewed_permission_profile_digest="sha256:" + "1" * 64,
    )
    monkeypatch.setattr(store, "list_application_access_grants", lambda *_args, **_kwargs: (observed,))
    request = (store, "demo", "release-v1", "user:1")
    access._decision_inputs(*request)
    observed = replace(observed, revision=2, application_roles=("editor",))
    store.marker_path.write_text("changed role", encoding="utf-8")
    access._decision_inputs(*request)
    observed = replace(observed, revision=3, explicit_denies=("workspace.write",))
    store.marker_path.write_text("new explicit deny", encoding="utf-8")
    access._decision_inputs(*request)
    store.marker_path.write_text("unrelated grant updated", encoding="utf-8")
    access._decision_inputs(*request)
    snapshot = access.decision_input_cache_diagnostics_snapshot()
    assert snapshot["grant_collection_invalidation_total"] == 3
    assert snapshot["grant_content_invalidation_total"] == 2
    assert snapshot["role_invalidation_total"] == snapshot["deny_invalidation_total"] == 1
    assert snapshot["live_policy_inputs"] == ["membership", "session", "approval"]


def test_decision_input_cache_reports_release_signature_invalidation(
    tmp_path: Path, monkeypatch
) -> None:
    _reset_cache(monkeypatch)
    store = _CompatibilityStore(tmp_path)
    request = (store, "demo", "release-v1", "user:1")

    access._decision_inputs(*request)
    store.release_path.write_text("replacement release", encoding="utf-8")
    access._decision_inputs(*request)

    snapshot = access.decision_input_cache_diagnostics_snapshot()
    assert snapshot["signature_invalidation_total"] == 1
    assert snapshot["release_invalidation_total"] == 1
    assert snapshot["grant_collection_invalidation_total"] == 0


def test_decision_input_cache_reports_source_change_retry(tmp_path: Path, monkeypatch) -> None:
    _reset_cache(monkeypatch)
    store = _CompatibilityStore(tmp_path)
    store.mutate_marker_on_grant_read = True

    access._decision_inputs(store, "demo", "release-v1", "user:1")

    snapshot = access.decision_input_cache_diagnostics_snapshot()
    assert snapshot["miss_total"] == 1
    assert snapshot["source_retry_total"] == 1
    assert snapshot["signature_invalidation_total"] == 0
    assert store.release_reads == 2
    assert store.grant_reads == 2


def test_decision_input_cache_requires_one_stable_source_cut(tmp_path: Path, monkeypatch) -> None:
    _reset_cache(monkeypatch)
    store = _CompatibilityStore(tmp_path)
    read_grants = store.list_application_access_grants

    def observe_changing_grants(application_id: str, *, subject_ref: str):
        grants = read_grants(application_id, subject_ref=subject_ref)
        store.marker_path.write_text("x" * (store.grant_reads + 1), encoding="utf-8")
        return grants

    request = (store, "demo", "release-v1", "user:1")
    with monkeypatch.context() as changing:
        changing.setattr(store, "list_application_access_grants", observe_changing_grants)
        with pytest.raises(access.ApplicationAccessError, match="application_access_inputs_changed"):
            access._decision_inputs(*request)
    assert store.grant_reads == 2
    snapshot = access.decision_input_cache_diagnostics_snapshot()
    assert snapshot["source_retry_total"] == snapshot["source_unstable_total"] == 1
    assert snapshot["size"] == 0

    access._decision_inputs(*request)
    access._decision_inputs(*request)
    assert store.grant_reads == 3
    assert access.decision_input_cache_diagnostics_snapshot()["hit_total"] == 1


def test_decision_input_cache_reports_eviction_and_prepared_owner_bypass(
    tmp_path: Path, monkeypatch
) -> None:
    _reset_cache(monkeypatch, capacity=1)
    store = _CompatibilityStore(tmp_path)
    access._decision_inputs(store, "demo", "release-v1", "user:1")
    access._decision_inputs(store, "demo", "release-v1", "user:2")

    class _PreparedStore(_CompatibilityStore):
        def addressed_application_access_grants(self, application_id, subject_ref):
            return ()

    prepared = _PreparedStore(tmp_path / "prepared")
    access._decision_inputs(prepared, "demo", "release-v1", "user:1")

    snapshot = access.decision_input_cache_diagnostics_snapshot()
    assert snapshot["size"] == 1
    assert snapshot["eviction_total"] == 1
    assert snapshot["prepared_owner_bypass_total"] == 1
    assert snapshot["miss_total"] == 2


def test_decision_input_cache_reports_uncacheable_store_bypass(monkeypatch) -> None:
    _reset_cache(monkeypatch)

    class _StoreWithoutStableIdentity:
        def get_release(self, application_id, release_digest):
            return object()

        def list_application_access_grants(self, application_id, *, subject_ref):
            return ()

    access._decision_inputs(
        _StoreWithoutStableIdentity(), "demo", "release-v1", "user:1"
    )

    snapshot = access.decision_input_cache_diagnostics_snapshot()
    assert snapshot["uncacheable_store_bypass_total"] == 1
    assert snapshot["miss_total"] == 0
    assert snapshot["size"] == 0


def test_decision_input_cache_diagnostics_endpoint_returns_snapshot(monkeypatch) -> None:
    expected = {
        "schema": "adaos.application_access_input_cache_diagnostics.v1",
        "scope": "process",
        "capacity": 256,
        "size": 1,
        "live_policy_inputs": ["membership", "session", "approval"],
        "hit_total": 2,
        "miss_total": 3,
        "signature_invalidation_total": 1,
        "release_invalidation_total": 1,
        "grant_collection_invalidation_total": 0,
        "grant_content_invalidation_total": 1,
        "role_invalidation_total": 1,
        "deny_invalidation_total": 0,
        "source_retry_total": 0,
        "source_unstable_total": 0,
        "eviction_total": 0,
        "prepared_owner_bypass_total": 0,
        "uncacheable_store_bypass_total": 0,
        "membership_commit_total": 1,
        "session_commit_total": 2,
        "approval_response_commit_total": 3,
        "approval_grant_commit_total": 4,
    }
    monkeypatch.setattr(
        application_access_api,
        "decision_input_cache_diagnostics_snapshot",
        lambda: expected,
    )

    assert application_access_api.decision_input_cache_diagnostics() == expected
    assert any(
        route.path == "/application-access/diagnostics/decision-input-cache"
        for route in application_access_api.router.routes
    )


@pytest.mark.parametrize(
    "path",
    (
        "/application-access/diagnostics/audit-queue",
        "/application-access/diagnostics/decision-input-cache",
    ),
)
def test_access_diagnostics_routes_reject_missing_token(monkeypatch, path: str) -> None:
    monkeypatch.setenv("ADAOS_TOKEN", "diagnostics-test-token")
    app = FastAPI()
    app.include_router(application_access_api.router)

    response = TestClient(app).get(path)

    assert response.status_code == 401


def test_access_diagnostics_openapi_contracts_include_schema_and_bounded_counts() -> None:
    app = FastAPI()
    app.include_router(application_access_api.router)
    app.dependency_overrides[require_token] = lambda: None
    schemas = app.openapi()["components"]["schemas"]
    expected_schemas = {
        "/application-access/diagnostics/audit-queue":
            "adaos.application_access_audit_queue_diagnostics.v1",
        "/application-access/diagnostics/decision-input-cache":
            "adaos.application_access_input_cache_diagnostics.v1",
    }
    for path, expected_schema in expected_schemas.items():
        response_schema = (
            app.openapi()["paths"][path]["get"]["responses"]["200"]["content"][
                "application/json"
            ]["schema"]
        )
        schema_name = response_schema["$ref"].rsplit("/", 1)[-1]
        properties = schemas[schema_name]["properties"]
        assert "schema" in properties
        assert "schema_version" not in properties
        assert properties["capacity"]["minimum"] == 1
        if path.endswith("decision-input-cache"):
            for name in ("membership", "session", "approval_response", "approval_grant"):
                assert properties[f"{name}_commit_total"]["minimum"] == 0
        response = TestClient(app).get(path)
        assert response.status_code == 200
        assert response.json()["schema"] == expected_schema
