from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from adaos.apps.api import application_registry_projection as registry_api
from adaos.apps.api.auth import require_token
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.application_registry_projection import _application_registry_startup_status
from adaos.services.applications.store import ApplicationStore


def test_application_registry_projection_diagnostics_api_uses_runtime_state(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    service = ApplicationRegistryProjection(state_dir)
    epoch = service.start_epoch(runtime_instance_id="runtime.api")
    service.navigation.rebuild_owner_operations(ApplicationStore(state_dir), "authoring")
    service.seal_epoch(epoch["epoch_id"], shutdown_request_id="shutdown.api")
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: str(state_dir)))

    app = FastAPI()
    app.include_router(registry_api.router, prefix="/api/application-registry")
    app.dependency_overrides[require_token] = lambda: None
    app.dependency_overrides[registry_api.get_ctx] = lambda: ctx
    client = TestClient(app)

    response = client.get("/api/application-registry/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["schema"] == "adaos.application.registry_projection.diagnostics.v1"
    assert payload["trusted_snapshot"]["trusted_snapshot"] is True
    assert payload["trusted_snapshot"]["sqlite_open_ms"] >= 0
    assert payload["trusted_snapshot"]["sqlite_epoch_query_ms"] >= 0
    assert payload["trusted_snapshot"]["sqlite_quick_check_ms"] >= 0
    assert payload["epoch"]["epoch_id"] == epoch["epoch_id"]
    assert payload["seal_receipt"]["shutdown_request_id"] == "shutdown.api"
    assert payload["query_sources"]["application_installed_summaries"] == "sqlite_projection"
    assert payload["startup_status"] == "untrusted_rebuild"
    authoring = payload["navigation"]["owner_operations"]["authoring"]
    assert authoring["ready"]
    assert authoring["last_preparation"]["epoch_id"] == epoch["epoch_id"]
    assert authoring["last_preparation"]["operations_examined"] == 0
    assert authoring["last_preparation"]["source_retries"] == 0
    assert authoring["last_preparation"]["phases_ms"]["native_source"] >= 0


def test_registry_diagnostics_expose_current_epoch_recovery_queue(tmp_path, monkeypatch):
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from test_application_registry_navigation import application

    service = ApplicationRegistryProjection(tmp_path)
    store = ApplicationStore(tmp_path)
    epoch = service.start_epoch(runtime_instance_id="runtime.recovery")
    native = store.save_application(application("recovery_fixture_application"), expected_revision=0)
    service.navigation.rebuild(store)
    service.navigation.begin_definition(native.application_id, native)

    def unavailable(*args):
        raise NavigationProjectionUnavailable("definition_source_unavailable")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(store, "observe_current_record", unavailable)
        assert service.navigation.recover_pending(store, older_than_seconds=0)["pending"] == 1
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    api = FastAPI()
    api.include_router(registry_api.router, prefix="/api/application-registry")
    api.dependency_overrides[registry_api.get_ctx] = lambda: ctx
    monkeypatch.setenv("ADAOS_TOKEN", "recovery-diagnostics-token")
    client = TestClient(api)
    route = "/api/application-registry/diagnostics"
    assert client.get(route).status_code == 401
    auth = {"X-AdaOS-Token": "recovery-diagnostics-token"}

    def observe():
        response = client.get(route, headers=auth)
        assert response.status_code == 200
        return response.json()["navigation"]

    blocked = observe()
    assert blocked["epoch_id"] == epoch["epoch_id"]
    assert blocked["pending_by_family"] == {"definition": 1}
    queue = blocked["recovery_queue"]
    assert queue["recent_passes"] == 1
    last = queue["last_pass"]
    assert last["examined"] == 1 and last["recovered"] == 0
    assert last["deferred_reasons"] == {"definition_source_unavailable": 1}
    assert all(value >= 0 for value in last["phases_ms"].values())
    assert last["elapsed_ms"] >= last["phases_ms"]["owner_lock_wait"]
    assert queue["p95_ms"]["max_queue_wait_ms"] == last["max_queue_wait_ms"]
    assert native.application_id not in json.dumps(queue)

    assert service.navigation.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert observe()["recovery_queue"]["recent_passes"] == 2
    service.start_epoch(runtime_instance_id="runtime.restarted")
    assert observe()["recovery_queue"] == {"recent_passes": 0}


def test_federated_catalog_diagnostics_explain_an_unprojected_trust_cut(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from test_application_trusted_metadata import _authority, _target

    projection = ApplicationRegistryProjection(tmp_path / "receiver")
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: projection.state_dir))
    api = FastAPI()
    api.include_router(registry_api.router, prefix="/api/application-registry")
    api.dependency_overrides[registry_api.get_ctx] = lambda: ctx
    monkeypatch.setenv("ADAOS_TOKEN", "federation-diagnostics-token")
    client = TestClient(api)
    issuer = _authority(tmp_path)
    pin = issuer.signers["root"].key_id
    arguments = {"metadata_root_key_id": pin}
    route = "/api/application-registry/diagnostics/federation"
    auth = {"X-AdaOS-Token": "federation-diagnostics-token"}
    assert client.get(route, params=arguments).status_code == 401

    def observe():
        response = client.get(route, params=arguments, headers=auth)
        assert response.status_code == 200
        return response.json()

    assert observe()["status"] == "not_observed"
    now = datetime.now(timezone.utc)
    public = _target(issuer)
    active = issuer.publish((public,), now=now)
    federation = projection.federation
    assert federation.import_catalog(pin, active, now=now) == 1
    recorded = observe()
    assert recorded["status"] == "current"
    assert recorded["public_release_count"] == 1
    assert recorded["accepted_bundle_digest"] == recorded["projected_bundle_digest"]

    empty = issuer.publish((), now=now)
    federation.metadata_client(pin).verify_catalog(empty, now=now)
    pending = observe()
    assert pending["status"] == "pending" and pending["reason_code"] == "federated_catalog_projection_pending"
    assert pending["accepted_bundle_digest"] != pending["projected_bundle_digest"]
    assert "public_release_count" not in pending

    assert federation.import_catalog(pin, empty, now=now) == 0
    current = observe()
    assert current["status"] == "current" and current["public_release_count"] == 0
    assert current["accepted_bundle_digest"] == pending["accepted_bundle_digest"]
    expires = datetime.fromisoformat(current["expires_at"])
    assert federation.catalog_diagnostics(pin, now=expires)["status"] == "stale"


def test_federated_diagnostics_pages_all_persisted_trust_heads(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from test_application_trusted_metadata import _authority, _target

    projection = ApplicationRegistryProjection(tmp_path / "receiver")
    federation = projection.federation
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: projection.state_dir))
    api = FastAPI()
    api.include_router(registry_api.router, prefix="/api/application-registry")
    api.dependency_overrides[registry_api.get_ctx] = lambda: ctx
    monkeypatch.setenv("ADAOS_TOKEN", "federation-diagnostics-token")
    client = TestClient(api)
    auth = {"X-AdaOS-Token": "federation-diagnostics-token"}
    route = "/api/application-registry/diagnostics/federation/catalogs"
    assert client.get(route).status_code == 401
    assert client.get(route, params={"limit": 0}, headers=auth).status_code == 422
    assert client.get(route, params={"after_metadata_root_key_id": "invalid"}, headers=auth).status_code == 422
    assert client.get(route, headers=auth).json()["catalogs"] == []

    as_of = datetime.now(timezone.utc)
    issuers = {state: _authority(tmp_path / state) for state in ("current", "pending", "stale")}
    pins = {state: issuer.signers["root"].key_id for state, issuer in issuers.items()}
    for state, issuer in issuers.items():
        published_at = as_of - timedelta(hours=2) if state == "stale" else as_of
        bundle = issuer.publish((_target(issuer),), now=published_at, freshness_hours=1)
        if state == "pending":
            federation.metadata_client(pins[state]).verify_catalog(bundle, now=published_at)
        else:
            assert federation.import_catalog(pins[state], bundle, now=published_at) == 1

    page = client.get(route, params={"limit": 2}, headers=auth).json()
    assert page["schema"] == "adaos.application.federated_catalog_diagnostics_page.v1"
    assert len(page["catalogs"]) == 2
    assert page["next_after_metadata_root_key_id"] == page["catalogs"][-1]["metadata_root_key_id"]
    following = client.get(route, params={"limit": 2, "after_metadata_root_key_id": page["next_after_metadata_root_key_id"]},
                           headers=auth).json()
    assert following["next_after_metadata_root_key_id"] is None
    catalogs = page["catalogs"] + following["catalogs"]
    assert [row["metadata_root_key_id"] for row in catalogs] == sorted(pins.values())
    assert {row["status"]: row["metadata_root_key_id"] for row in catalogs} == pins
    assert catalogs == [federation.catalog_diagnostics(pin, now=as_of) for pin in sorted(pins.values())]

    stale = issuers["stale"]
    assert federation.import_catalog(pins["stale"], stale.publish((_target(stale),), now=as_of), now=as_of) == 1
    refreshed = {row["metadata_root_key_id"]: row for row in client.get(route, headers=auth).json()["catalogs"]}
    assert refreshed[pins["stale"]]["status"] == "current"
    assert all(refreshed[row["metadata_root_key_id"]] == row for row in catalogs if row["status"] != "stale")
    assert ApplicationStore(projection.state_dir).list_installations() == ()

    pending_path = federation.metadata_client(pins["pending"]).state_path
    damaged = json.loads(pending_path.read_text(encoding="utf-8"))
    pending_path.write_text(json.dumps({**damaged, "last_bundle_digest": []}), encoding="utf-8")
    statuses = {row["metadata_root_key_id"]: row["status"] for row in client.get(route, headers=auth).json()["catalogs"]}
    assert statuses == {pins["current"]: "current", pins["pending"]: "unavailable", pins["stale"]: "current"}


def test_application_registry_diagnostics_api_surfaces_invalid_database(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "applications" / "registry.sqlite3"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"not a SQLite database")
    original_bytes = db_path.read_bytes()
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: str(state_dir)))

    app = FastAPI()
    app.include_router(registry_api.router, prefix="/api/application-registry")
    app.dependency_overrides[require_token] = lambda: None
    app.dependency_overrides[registry_api.get_ctx] = lambda: ctx
    client = TestClient(app)

    response = client.get("/api/application-registry/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["startup_status"] == "invalid"
    assert payload["startup_status_reason"] == "sqlite_database_invalid"
    assert payload["trusted_snapshot"]["trusted_snapshot"] is False
    assert payload["projection_status"] == "invalid"
    assert payload["diagnostics_available"] is False
    assert payload["diagnostics_error"]
    assert payload["snapshot_failure_evidence"]["status"] == "retained"
    evidence_path = db_path.parent / "snapshot-failure-evidence.json"
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert evidence["schema"] == "adaos.application.registry_snapshot_failure_evidence.v1"
    assert evidence["observations"][-1]["reason"] == "sqlite_database_invalid"
    assert evidence["observations"][-1]["database"]["size_bytes"] == len(original_bytes)
    assert db_path.read_bytes() == original_bytes

    repeated = client.get("/api/application-registry/diagnostics").json()
    assert repeated["snapshot_failure_evidence"]["status"] == "retained"
    assert len(json.loads(evidence_path.read_text(encoding="utf-8"))["observations"]) == 1

    db_path.unlink()
    replacement = ApplicationRegistryProjection(state_dir)
    with closing(replacement._connect()):
        pass
    recovered = client.get("/api/application-registry/diagnostics").json()
    assert recovered["diagnostics_available"] is True
    assert recovered["snapshot_failure_evidence"]["status"] == "retained"
    assert recovered["snapshot_failure_evidence"]["observations"][-1]["record_id"] == (
        payload["snapshot_failure_evidence"]["record_id"]
    )


def test_application_registry_diagnostics_api_degrades_when_database_cannot_open(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    db_path = state_dir / "applications" / "registry.sqlite3"
    db_path.mkdir(parents=True)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: str(state_dir)))

    app = FastAPI()
    app.include_router(registry_api.router, prefix="/api/application-registry")
    app.dependency_overrides[require_token] = lambda: None
    app.dependency_overrides[registry_api.get_ctx] = lambda: ctx
    client = TestClient(app)

    response = client.get("/api/application-registry/diagnostics")

    assert response.status_code == 200
    payload = response.json()
    assert payload["startup_status"] == "degraded"
    assert payload["startup_status_reason"] == "registry_projection_database_unavailable"
    assert payload["trusted_snapshot"]["trusted_snapshot"] is False
    assert payload["projection_status"] == "untrusted_rebuild"
    assert payload["diagnostics_available"] is False
    assert payload["diagnostics_error"]
    assert payload["snapshot_failure_evidence"]["status"] == "retained"


def test_application_registry_diagnostics_require_prepared_operations(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    service = ApplicationRegistryProjection(state_dir)
    service.start_epoch(runtime_instance_id="runtime.ready")
    service.navigation.rebuild(ApplicationStore(state_dir))

    rebuilding = service.diagnostics()

    assert rebuilding["trusted_snapshot"]["projection_status"] == "untrusted_rebuild"
    assert rebuilding["navigation"]["status"] == "ready"
    assert rebuilding["navigation"]["operations_ready"] is False
    assert rebuilding["startup_status"] == "degraded"
    assert rebuilding["startup_status_reason"] == "operation_projection_unprepared"

    service.navigation.rebuild_operations(ApplicationStore(state_dir))
    native_unprepared = service.diagnostics()
    assert native_unprepared["startup_status"] == "degraded"
    assert native_unprepared["startup_status_reason"] == "native_operation_projection_unprepared"
    for family in ("authoring", "distribution"):
        service.navigation.rebuild_owner_operations(ApplicationStore(state_dir), family)
    ready = service.diagnostics()

    assert ready["trusted_snapshot"]["projection_status"] == "untrusted_rebuild"
    assert ready["navigation"]["operations_ready"] is True
    assert ready["startup_status"] == "ready"
    assert ready["startup_status_reason"] is None


def test_application_registry_diagnostics_report_warming_from_trusted_snapshot(
    tmp_path: Path,
) -> None:
    service = ApplicationRegistryProjection(tmp_path / "state")
    previous_epoch = service.start_epoch(runtime_instance_id="runtime.previous")
    service.seal_epoch(previous_epoch["epoch_id"], shutdown_request_id="shutdown.previous")
    previous_trust = service.snapshot_trust_state()

    service.start_epoch(
        runtime_instance_id="runtime.current",
        previous_snapshot_trust=previous_trust,
    )
    diagnostics = service.diagnostics()

    assert diagnostics["trusted_snapshot"]["reason"] == "epoch_open"
    assert diagnostics["runtime_start_snapshot_trust"]["trusted_snapshot"] is True
    assert diagnostics["navigation"]["status"] == "unprepared"
    assert diagnostics["startup_status"] == "warming"
    assert diagnostics["startup_status_reason"] == "navigation_profile_not_ready"


@pytest.mark.parametrize(
    ("snapshot", "runtime_start", "navigation", "expected"),
    [
        ({"projection_status": "invalid", "reason": "sqlite_integrity_failed"}, {}, {},
         ("invalid", "sqlite_integrity_failed")),
        ({"projection_status": "untrusted_rebuild"}, {},
         {"status": "ready", "pending_intents": 0, "operations_ready": True},
         ("ready", None)),
        ({}, {}, {"status": "ready", "pending_intents": 1, "operations_ready": True},
         ("degraded", "navigation_authority_obligations_pending")),
        ({}, {}, {"status": "ready", "pending_intents": 0, "operations_ready": False},
         ("degraded", "operation_projection_unprepared")),
        ({}, {"trusted_snapshot": True}, {"status": "unprepared"},
         ("warming", "navigation_profile_not_ready")),
        ({}, {"trusted_snapshot": False, "reason": "seal_incomplete"}, {"status": "rebuilding"},
         ("untrusted_rebuild", "seal_incomplete")),
        ({}, {}, {"status": "unexpected"}, ("degraded", "navigation_status_unknown")),
    ],
)
def test_application_registry_startup_status_maps_owner_observations(
    snapshot, runtime_start, navigation, expected,
) -> None:
    assert _application_registry_startup_status(snapshot, runtime_start, navigation) == expected
