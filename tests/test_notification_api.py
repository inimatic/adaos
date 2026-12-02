import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api.notifications import router
from adaos.domain.personalization_access import SessionKey, SubjectRef
from adaos.services.agent_context import get_ctx
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.notifications.endpoints import EndpointService
from adaos.services.personalization_runtime import personalization_access_service
from test_notification_runtime import notification_runtime, emit


@pytest.fixture
def notification_clients(notification_runtime):
    ctx = get_ctx()
    ctx.config = SimpleNamespace(subnet_id="A")
    policy = DesktopAccessService()
    app = FastAPI()
    app.include_router(router, prefix="/api")
    clients = []
    for user in ("one", "two"):
        session = "notify-api-" + user
        policy.access.put_session(SessionKey(session_id=session, key_id="test",
            subject=SubjectRef("user", user), expires_at=time.time() + 3600))
        credential = policy.issue_credential(DesktopPrincipal(SubjectRef("session", session), session))["access_token"]
        clients.append(TestClient(app, headers={"X-AdaOS-Desktop-Credential": credential}))
    return notification_runtime, clients, policy


def test_desktop_pa_rule_is_private_and_revision_checked(notification_clients):
    _, (one, two), _ = notification_clients
    path = "/api/notifications/pending-action-channels"
    initial = one.get(path, params={"application_id": "reviews"})
    assert initial.status_code == 200 and initial.headers["Cache-Control"] == "private, no-store"
    assert initial.json()["rule"] is None
    request = {
        "application_id": "reviews", "expected_revision": initial.json()["revision"],
        "choice": {"mode": "off", "endpoint_ids": ["legacy-destination"]},
    }
    saved = one.patch(path, json=request)
    assert saved.status_code == 200, saved.text
    assert saved.json()["effective"]["mode"] == "off"
    assert saved.json()["rule"]["endpoint_ids"] == []
    assert one.get(path).json()["effective"]["mode"] == "center_only"
    assert two.get(path, params={"application_id": "reviews"}).json()["rule"] is None
    assert one.patch(path, json=request).status_code == 409
    assert one.patch(path, json={**request, "principal_ref": "user:two"}).status_code == 422


def test_source_activity_explanation_and_exact_scoped_rule(notification_clients):
    from dataclasses import replace

    (service, binding, _, clock), (one, two), _ = notification_clients
    clock[0] = time.time()
    receipt = emit(service, replace(binding, principal_ref="user:one"))
    path = "/api/notifications"
    records = one.get(path + "/sources").json()["items"]
    assert len(records) == 1 and records[0]["events_observed"] == 1
    assert "text" not in records[0] and two.get(path + "/sources").json()["items"] == []
    explanation_path = path + "/records/" + receipt["notification_id"] + "/explanation"
    explanation = one.get(explanation_path).json()
    assert explanation["eligibility"]["reason"] == "current_user"
    assert two.get(explanation_path).status_code == 404
    scope = {k: v for k, v in explanation["scope"].items() if k != "subnet_ref"}
    request = {"scope": scope, "expected_revision": 0, "choice": {"mode": "off", "endpoint_ids": []}}
    assert one.post(path + "/rules/preview", json=request).json()["effective"]["mode"] == "off"
    assert one.post(path + "/rules/inspect", json=scope).json()["rule"] is None
    saved = one.patch(path + "/rules", json=request)
    assert saved.status_code == 200 and saved.json()["rule"]["mode"] == "off"
    assert one.patch(path + "/rules", json=request).status_code == 409
    assert one.get(path + "/preferences").json()["rules"][0]["scope"] == explanation["scope"]
    assert two.post(path + "/rules/inspect", json=scope).json()["rule"] is None
    reset = one.patch(path + "/rules", json={**request, "expected_revision": 1, "choice": None}).json()
    assert reset["rule"] is None and reset["effective"]["mode"] == "center_only"


def test_pa_timing_without_destinations_saves_as_center_only(notification_clients):
    _, (one, _), _ = notification_clients
    path = "/api/notifications/pending-action-channels"
    revision = one.get(path).json()["revision"]
    result = one.patch(path, json={"expected_revision": revision, "choice": {"mode": "digest", "endpoint_ids": []}})
    assert result.status_code == 200, result.text
    assert result.json()["rule"]["mode"] == "center_only"


def test_http_private_state_cas_and_spoofing(notification_clients):
    (service, binding, _, clock), (one, two), policy = notification_clients
    from dataclasses import replace
    receipt = emit(service, replace(binding, principal_ref="user:one"))
    path = "/api/notifications"
    first = one.get(path)
    assert first.status_code == 200, first.text
    assert first.headers["Cache-Control"] == "private, no-store"
    assert first.json()["items"][0]["notification_id"] == receipt["notification_id"]
    assert two.get(path).json()["items"] == []
    assert two.get(path + "/records/" + receipt["notification_id"]).status_code == 404
    prefs = one.get(path + "/preferences").json()
    prefs["defaults"]["mode"] = "off"
    data = {"settings": prefs, "expected_revision": 0}
    assert one.put(path + "/preferences", json={**data, "principal_ref": "user:two"}).status_code == 422
    assert one.put(path + "/preferences", json=data).status_code == 200
    assert one.put(path + "/preferences", json=data).status_code == 409
    assert two.get(path + "/preferences").json()["revision"] == 0
    session = policy.access.store.get_session("notify-api-one")
    policy.access.store.update_session("notify-api-one", {"expires_at": time.time() - 1})
    assert one.get(path).status_code == 401


def test_delivery_discovers_bindings_and_retains_the_view_when_discovery_fails(notification_clients, monkeypatch):
    _, (one, _), _ = notification_clients
    discovered = []

    def discover(_service, principal, subnet):
        discovered.append((principal, subnet))
        raise OSError("Temporary discovery failure")

    monkeypatch.setattr(EndpointService, "discover_messengers", discover)
    path = "/api/notifications/pending-action-channels"
    delivery = one.get(path + "/delivery", params={"action_id": "case.1", "discover": True})
    assert delivery.status_code == 200 and delivery.headers["Cache-Control"] == "private, no-store"
    assert delivery.json() == {"items": [], "source_available": False, "discovery_failed": True}
    settings = one.get(path, params={"discover": True})
    assert settings.status_code == 200
    assert settings.json()["discovery_failed"] is True
    assert settings.json()["effective"]["mode"] == "center_only"
    assert discovered == [("user:one", "subnet:A")] * 2


def test_devices_bind_opaque_session_without_exposing_route(notification_clients):
    _, (one, two), _ = notification_clients
    path = "/api/notifications"
    response = one.post(path + "/devices", json={"kind": "browser", "permission": "granted"})
    assert response.status_code == 200, response.text
    endpoint = response.json()
    assert "route_id" not in endpoint and "session_ref" not in endpoint
    token = endpoint.pop("device_session_token")
    assert len(token) == 48
    assert one.get(path + "/endpoints/" + endpoint["endpoint_id"] + "/pending").json() == {"items": []}
    assert two.get(path + "/endpoints").json()["items"] == []
    assert two.patch(path + "/endpoints/" + endpoint["endpoint_id"],
                     json={"status": "paused", "expected_revision": 1}).status_code == 403
    assert one.post(path + "/devices", json={"kind": "browser", "principal_ref": "user:two"}).status_code == 422


def test_channels_default_to_personal_live_destinations(notification_clients):
    (service, _, _, _), (one, two), _ = notification_clients
    path = "/api/notifications"
    retired = one.post(path + "/devices", json={"kind": "browser", "permission": "granted"}).json()
    one.cookies.clear()
    guest = one.post(path + "/devices", json={"kind": "browser", "permission": "granted"}).json()
    one.cookies.clear()
    active = one.post(path + "/devices", json={
        "kind": "browser", "permission": "granted", "speech_playback": True,
    }).json()
    other = two.post(path + "/devices", json={"kind": "browser", "permission": "granted"}).json()
    with service.store.connect() as con:
        con.execute("UPDATE notification_endpoints SET observed_at=0 WHERE endpoint_id=?", (retired["endpoint_id"],))
        con.execute("""UPDATE notification_endpoints SET capabilities_json=json_set(
            capabilities_json, '$.source_audience', 'guest') WHERE endpoint_id=?""", (guest["endpoint_id"],))
        con.execute("UPDATE notification_endpoints SET label='Office desktop' WHERE endpoint_id=?", (active["endpoint_id"],))
        con.commit()
    initial = one.get(path + "/channels")
    assert initial.status_code == 200 and initial.headers["Cache-Control"] == "private, no-store"
    directory = initial.json()
    assert directory["has_inactive"] and not directory["can_discover"]
    assert [(item["endpoint_id"], item["label"], item["speech_ready"]) for item in directory["items"]] == [
        (active["endpoint_id"], "Office desktop", True),
    ]
    with_inactive = one.get(path + "/channels", params={"include_inactive": "true"}).json()["items"]
    assert [(item["endpoint_id"], item["available"]) for item in with_inactive] == [
        (active["endpoint_id"], True), (retired["endpoint_id"], False),
    ]
    assert [item["endpoint_id"] for item in two.get(path + "/channels").json()["items"]] == [other["endpoint_id"]]


def test_device_session_capability_works_without_cross_origin_cookies(notification_clients):
    _, (one, _), _ = notification_clients
    enrolled = one.post(
        "/api/notifications/devices",
        json={"kind": "browser", "permission": "granted"},
    ).json()
    one.cookies.clear()

    response = one.get(
        "/api/notifications/endpoints/" + enrolled["endpoint_id"] + "/pending",
        headers={"X-AdaOS-Notification-Session": enrolled["device_session_token"]},
    )

    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_bad_credential_never_falls_back_to_owner(notification_clients, monkeypatch):
    _, (one, _), _ = notification_clients
    monkeypatch.setenv("ADAOS_TOKEN", "notify-test-owner")
    result = one.get("/api/notifications", headers={"X-AdaOS-Token": "notify-test-owner",
        "X-AdaOS-Desktop-Credential": "adaos-desktop-v1.invalid.secret"})
    assert result.status_code == 401


def test_export_and_erase_are_private_and_preserve_other_user(notification_clients):
    from dataclasses import replace
    (service, binding, _, _), (one, two), _ = notification_clients
    first = emit(service, replace(binding, principal_ref="user:one"))
    second = emit(service, replace(binding, principal_ref="user:two"))
    exported = one.get("/api/notifications/export").json()
    assert {row["notification_id"] for row in exported["items"]} == {first["notification_id"]}
    erased = one.delete("/api/notifications/history")
    assert erased.status_code == 200, erased.text
    assert erased.json()["deleted_records"] == 1
    assert "remote_pending_cleanup" in erased.json()
    assert one.get("/api/notifications/export").json()["items"] == []
    assert two.get("/api/notifications").json()["items"][0]["notification_id"] == second["notification_id"]


def test_history_clear_preserves_consent_but_explicit_data_reset_revokes_it(notification_clients):
    _, (one, _), _ = notification_clients
    endpoint = one.post("/api/notifications/devices", json={"kind": "browser", "permission": "granted"}).json()
    path = "/api/notifications"
    result = one.delete(path + "/history")
    assert result.json()["notification_grants"] == "preserved"
    assert one.get(path + "/endpoints").json()["items"][0]["status"] == "active"
    result = one.delete(path + "/data")
    assert result.json()["notification_grants"] == "revoked"
    assert one.get(path + "/endpoints").json()["items"][0]["status"] == "revoked"


def test_management_cannot_select_a_foreign_endpoint(notification_clients):
    _, (one, two), _ = notification_clients
    endpoint = one.post("/api/notifications/devices", json={"kind": "browser", "permission": "granted"}).json()
    prefs = two.get("/api/notifications/preferences").json()
    prefs["defaults"] = {"mode": "immediate", "endpoint_ids": [endpoint["endpoint_id"]]}
    result = two.put("/api/notifications/preferences", json={"settings": prefs, "expected_revision": 0})
    assert result.status_code == 403
    assert two.get("/api/notifications/preferences").json()["revision"] == 0
