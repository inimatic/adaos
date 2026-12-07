import re

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from adaos.apps.api import notification_relay_http as egress
from adaos.apps.api.notifications import relay_router
from adaos.services.notifications import relay


@pytest.mark.parametrize("delay,source_reason,expected", [
    (0.50, None, "authorized"),
    (0.75, None, "source_check_pending"),
    (1.69, None, "source_check_pending"),
    (1.69, "decision_changed", "decision_changed"),
])
def test_provider_proof_is_current_when_asgi_releases_body(monkeypatch, caplog, delay, source_reason, expected):
    wall = [200.125]
    monkeypatch.setattr(egress, "time", lambda: wall[0])
    monkeypatch.setattr(egress._LOG, "handlers", [caplog.handler])
    calls = []

    def authorize(intent_id, token):
        calls.append((intent_id, token))
        return relay._proof(intent_id, {"expires_at": 200.875}, wall[0], reason=source_reason,
                            update_digest="example-digest" if source_reason is None else None)

    app = FastAPI()
    app.include_router(relay_router, prefix="/api")
    monkeypatch.setattr(relay, "authorize", authorize)

    @app.middleware("http")
    async def delayed_handoff(request: Request, call_next):
        response = await call_next(request)
        wall[0] += delay
        response.headers["Access-Control-Allow-Origin"] = "https://example.test"
        return response

    app.add_middleware(egress.NotificationRelayEgress)
    with TestClient(app) as client:
        response = client.post("/api/notification-relay/authorize", json={"intent_id": "notice.test", "token": "b" * 48})
    proof = response.json()
    assert response.status_code == 200 and proof["reason"] == expected
    assert proof["intent_id"] == "notice.test" and calls == [("notice.test", "b" * 48)]
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["access-control-allow-origin"] == "https://example.test"
    assert int(response.headers["content-length"]) == len(response.content)
    assert re.fullmatch(r"queue;dur=\d+\.\d, authority;dur=\d+\.\d, dispatch;dur=\d+\.\d", response.headers["server-timing"])
    assert ("expired before HTTP response dispatch" in caplog.text) == (expected == "source_check_pending")
    assert "b" * 48 not in caplog.text
    if expected == "authorized":
        assert proof["allowed"] and proof["valid_until"] == 200.875 and proof["message_update_digest"] == "example-digest"
    else:
        assert not proof["allowed"] and "message_update_digest" not in proof
        if expected == "source_check_pending":
            assert proof["valid_until"] == wall[0] and proof["next_eligible_at"] == wall[0] + 8
        else:
            assert proof["next_eligible_at"] is None


def test_invalid_check_and_unrelated_paths_keep_their_http_behavior(monkeypatch):
    app = FastAPI()
    app.include_router(relay_router, prefix="/api")
    app.add_middleware(egress.NotificationRelayEgress)

    @app.get("/health/ready")
    async def ready():
        return {"ok": True}

    def reject(*args):
        raise PermissionError("invalid notification relay check")

    monkeypatch.setattr(relay, "authorize", reject)
    with TestClient(app) as client:
        bad = client.post("/api/notification-relay/authorize", json={"intent_id": "old", "token": "b" * 48})
        health = client.get("/health/ready")
    assert bad.status_code == 403 and "server-timing" not in bad.headers
    assert health.json() == {"ok": True} and "server-timing" not in health.headers
