from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from adaos.services.agent_context import get_ctx
from adaos.services.join_codes import (
    JoinCodeConsumed,
    JoinCodeExpired,
    JoinCodeNotFound,
    JoinCodeTransportRequired,
    create,
    consume,
    consume_any,
)


def _store_path() -> Path:
    return get_ctx().paths.base_dir() / "join_codes.json"


def test_join_code_one_time() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, ctx=get_ctx())
    rec = consume(code=info.code, subnet_id="subnet-1", ctx=get_ctx())
    assert rec["consumed_at"] is not None
    with pytest.raises(JoinCodeConsumed):
        consume(code=info.code, subnet_id="subnet-1", ctx=get_ctx())


def test_join_code_wrong_subnet() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, ctx=get_ctx())
    with pytest.raises(JoinCodeNotFound):
        consume(code=info.code, subnet_id="subnet-2", ctx=get_ctx())


def test_join_code_expired() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, ctx=get_ctx())
    path = _store_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    codes = data["codes"]
    # Force expiry for this code by expiring everything older than now.
    now = time.time()
    for rec in codes.values():
        if isinstance(rec, dict) and rec.get("subnet_id") == "subnet-1":
            rec["expires_at"] = now - 1
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(JoinCodeExpired):
        consume(code=info.code, subnet_id="subnet-1", ctx=get_ctx())


def test_join_code_consume_any_one_time() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, meta={"k": "v"}, ctx=get_ctx())
    rec = consume_any(code=info.code, ctx=get_ctx())
    assert rec["subnet_id"] == "subnet-1"
    assert rec["meta"]["k"] == "v"
    with pytest.raises(JoinCodeConsumed):
        consume_any(code=info.code, ctx=get_ctx())


def test_targeted_join_code_requires_its_member_and_https_and_is_single_use() -> None:
    ctx = get_ctx()
    info = create(subnet_id="subnet-1", member_node_id="member-1", ctx=ctx)
    assert len(info.code.replace("-", "")) == 12
    with pytest.raises(JoinCodeNotFound):
        consume_any(code=info.code, ctx=ctx)
    with pytest.raises(JoinCodeNotFound):
        consume(code=info.code, subnet_id="subnet-1", member_node_id="member-2", protected_transport=True, ctx=ctx)
    with pytest.raises(JoinCodeTransportRequired):
        consume(code=info.code, subnet_id="subnet-1", member_node_id="member-1", ctx=ctx)

    def consume_once():
        try:
            return consume(code=info.code, subnet_id="subnet-1", member_node_id="member-1", protected_transport=True, ctx=ctx)
        except JoinCodeConsumed:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(consume_once) for _ in range(2)]
        outcomes = [result for attempt in attempts if (result := attempt.result()) is not None]
    assert len(outcomes) == 1
    assert outcomes[0]["member_node_id"] == "member-1"


def test_dedicated_trial_issues_invitation_from_hub_authority(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from adaos.sdk.manage import dedicated_cpu

    owner = get_ctx()
    trial = SimpleNamespace(config=SimpleNamespace(subnet_id="sn_trial"), authority_context=owner,
                            paths=SimpleNamespace(base_dir=lambda: tmp_path / "isolated-trial"))
    submitted = {}

    def request(method, path, *, json, timeout):
        assert method == "POST" and timeout > 0
        if path == "/v1/subnets/join-code":
            return {"code": "ABCDEF-GHJKLM"}
        assert path == "/v1/dedicated-cpu"
        submitted.update(json)
        return {"ok": True}

    monkeypatch.setattr(dedicated_cpu, "require_ctx", lambda: trial)
    monkeypatch.setattr(dedicated_cpu, "_require_desktop_admin", lambda _: None)
    monkeypatch.setattr(dedicated_cpu, "_status", lambda _: {"can_allocate": True, "offer": {"hourly_kopecks": 636}})
    monkeypatch.setattr(dedicated_cpu, "_client", lambda _: SimpleNamespace(base_url="https://root.test.invalid", request=request))
    monkeypatch.setattr(dedicated_cpu.access, "invocation", lambda: {"idempotency_key": "fixture-create"})

    assert dedicated_cpu.change("create", confirmed_hourly_kopecks=636)["ok"]
    pairing = submitted["pairing"]
    assert pairing["registration_code"] == "ABCDEFGHJKLM"
    assert "-" not in pairing["code"]
    receipt = consume(code=pairing["code"], subnet_id="sn_trial", member_node_id=pairing["member_id"],
                      protected_transport=True, ctx=owner)
    assert receipt["member_node_id"] == pairing["member_id"]
    assert not (trial.paths.base_dir() / "join_codes.json").exists()


@pytest.mark.asyncio
async def test_pairing_via_the_authenticated_root_loopback_uses_the_hub_invitation():
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from adaos.apps.api.join_api import router
    from adaos.services.access_links import authorize_member_connection

    owner = get_ctx()
    owner.config = SimpleNamespace(role="hub", subnet_id="subnet-1", node_id="hub-1", token="fixture-core-control")
    info = create(subnet_id="subnet-1", member_node_id="member-1", ctx=owner)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    payload = {"code": info.code, "node_id": "member-1", "member_identity_version": 1}
    headers = {"X-AdaOS-Token": owner.config.token, "X-AdaOS-Route": "root-routed",
               "X-AdaOS-Route-Authenticated": "1", "X-AdaOS-Route-Principal": "verified"}

    async with AsyncClient(transport=ASGITransport(app=app, client=("192.0.2.1", 49152)), base_url="http://hub") as client:
        response = await client.post("/api/node/join", headers=headers, json=payload)
        assert response.status_code == 403
    async with AsyncClient(transport=ASGITransport(app=app, client=("127.0.0.1", 49152)), base_url="http://hub") as client:
        response = await client.post("/api/node/join", headers=headers, json=payload)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        data = response.json()
        assert data["member_identity_version"] == 1 and data["diagnostics"]["hub_node_id"] == "hub-1"
        denial, verifier = authorize_member_connection("member-1", "subnet-1", data["token"])
        assert denial is None and verifier
        response = await client.post("/api/node/join", headers=headers, json=payload)
        assert response.status_code == 409


def test_cli_keeps_the_current_routing_session_when_pairing_the_member(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from adaos.apps.cli.commands import node

    hub_url = "https://root.test.invalid/hubs/subnet-1"
    credential = "adaos-member-1." + "x" * 43
    config = SimpleNamespace(role="member", hub_url=hub_url, subnet_id="subnet-1", node_id="member-1",
                             ca_cert_path=lambda: tmp_path / "absent.pem",
                             root_settings=SimpleNamespace(base_url="https://root.test.invalid"))
    saved = {}

    def post(url, *, json, timeout, headers, allow_redirects):
        assert url == hub_url + "/api/node/join" and not allow_redirects and timeout > 0
        assert headers == {"X-AdaOS-Token": "fixture-routing-session"}
        assert json["node_id"] == "member-1" and json["member_identity_version"] == 1
        return SimpleNamespace(status_code=200, json=lambda: {
            "subnet_id": "subnet-1", "token": credential, "member_identity_version": 1,
            "hub_url": hub_url, "diagnostics": {"hub_node_id": "hub-1"},
        })

    monkeypatch.setattr(node.requests, "Session", lambda: SimpleNamespace(post=post))
    monkeypatch.setattr(node, "load_config", lambda: config)
    monkeypatch.setattr(node, "load_member_hub_token", lambda: "fixture-routing-session")
    monkeypatch.setattr(node, "save_config", lambda _config: None)
    monkeypatch.setattr(node, "save_node_runtime_state", lambda **state: saved.update(state))
    monkeypatch.setattr(node, "_request_local_member_activation", lambda *_args, **_kwargs: {})
    node.node_join(code="fixture", root=hub_url, hub_url=None, json_output=True, paired=True)

    assert "member_hub_token" not in saved
    assert saved["member_link_pairing"] == node.MemberLinkPairing(hub_url, "hub-1", credential, routed=True)


@pytest.mark.parametrize("routed", [False, True])
def test_member_pairing_persists_its_transport_across_runtime_loads(routed):
    from adaos.services.node_runtime_state import MemberLinkPairing, load_member_link_pairing, save_node_runtime_state

    pairing = MemberLinkPairing("https://hub.test.invalid/hubs/subnet-1", "hub-1", "fixture-member-credential",
                                routed=routed)
    state = save_node_runtime_state(role="member", member_link_pairing=pairing)

    assert ("routed" in state["member_link_pairing"]) == routed
    assert load_member_link_pairing() == pairing
